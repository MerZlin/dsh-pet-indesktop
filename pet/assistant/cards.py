# -*- coding: utf-8 -*-
"""助手的消息格、步骤时间线、意图卡与空态（第三版：蓝白工作台）。

方向词：**清爽蓝白，带桌宠本人**。用户在第三轮的原话是"配色走桌宠形象那样""太文艺"
"左上角字印算了，沿用之前做法用桌宠缩略图""设置页太丑太违和"，所以这一版：

- 助手头像、侧栏品牌、空态大图三处都是**同一张桌宠缩略图**（`chrome.PetAvatar`）；
- 消息：用户蓝底白字右对齐；助手是**白色圆角卡**（边 `BORDER`、radius 12），
  **头像 28 在卡头左端**（一轮一张卡，卡贴内容轴，D1）；
- 卡左内缘一条 **3px 水线**（`WaterLine`）：轨道 + 按完成度上涨的填充；
- 交付单三行（`DeliveryFacts`）：动了什么 / 没动什么 / 下一步，取不到的行整行不显示；
- 步骤：浅蓝竖线 + 圆点/勾的时间线（行首 glyph 换成同语义矢量图标），终态折叠成「N 步 ›」；
- 失败：**白底卡**（D2）+ 红水线 + 卡头签「没做成」+ FAIL_TEXT 原因行 + 折叠技术详情；
- 空态：88px 桌宠大图（淡蓝光环）+「今天想让我做什么？」+ 三张**横向意图卡**，
  窄窗自动改竖排；点卡仍然**只填输入框、不替用户发送**。

能复用的叶子照旧复用：Markdown 渲染（`pet/chat/markdown_view`）、思考折叠
（`activity_view.ThinkingPanel`，自带凭据闸）、执行卡（`exec_card`）；授权面只有
`pet/chat/exec_confirm` 一个，本模块不碰。
"""

from __future__ import annotations

import re
import time
from html import escape

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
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
from ..chat.agent_progress import TOOL_SPECS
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
#: 卡头高度（§3）：28 头像 + 名称/签/用时一行 + 右侧「N 步 ›」与 ⋯
CARD_HEAD_HEIGHT = theme.CARD_HEAD_HEIGHT
#: 卡头 `⋯` 按钮的边长（22 = 与状态签/徽标同高，方形按钮因此与签齐平）
CARD_MENU_SIZE = theme.TAG_HEIGHT

#: 代码块最多显示多少行（超出后块内纵向滚动，气泡不跟着长）
CODE_MAX_ROWS = 16

#: 围栏代码块的开头/结尾（``` 或 ~~~，可带语言标记）
_FENCE = re.compile(r"^\s{0,3}(?:```|~~~)([\w+.#-]*)\s*$")

#: 状态的**文字**说明。终态签是**卡头**那枚小药丸：失败签「没做成」是承重决定 D2
#: 的一半（另一半是白底 + 左水线），完成签「做完了」用 `SUCCESS` / `SUCCESS_BG`。
STATE_TAGS = {
    STATE_STREAMING: "进行中",
    STATE_DONE: "做完了",
    STATE_FAILED: "没做成",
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

#: 播报 glyph 的读写分类：只读的一类才敢说"没改过文件"。`⏰`（定时任务）有列表也有
#: 新建，归到"看不出"，不确定就不说。
_READ_ONLY_GLYPHS = frozenset({"📁", "🔍", "📄", "👀"})
_WRITE_GLYPHS = frozenset({"✍", "✍️", "✂", "✂️", "📦", "🖥", "🖥️", "🧠", "↩", "↩️"})

#: 步骤行首 glyph → **同语义矢量图标名**（`pet/context_menus/icons.py` 的既有语义名）。
#: 这张表由上面两个分组派生：键必须恰好等于 `_READ_ONLY_GLYPHS | _WRITE_GLYPHS`
#: （`tests/test_assistant_visual_tokens.py` 钉住），加一个 glyph 就得同时给它图标。
#: 图标只做分类，**不上屏文字**：emoji 不许出现在任何 QLabel 里（同一条守卫）。
STEP_ICON_NAMES = {
    # 只读：看目录 / 搜 / 读文件 / 看屏幕
    "📁": "file",
    "🔍": "search",
    "📄": "file",
    "👀": "screen",
    # 写类：写 / 改 / 撤销 / 搬 / 记一条 / 跑命令
    "✍": "edit",
    "✍️": "edit",
    "✂": "edit",
    "✂️": "edit",
    "↩": "back",
    "↩️": "back",
    "📦": "download",
    "🧠": "pin",
    "🖥": "tools",
    "🖥️": "tools",
}

#: 步骤节点与图标的颜色（`✓` 完成是一支低饱和绿，`×` 失败是图形红）。
_STEP_COLORS = {
    STEP_OK: theme.SUCCESS,
    STEP_RUNNING: theme.PRIMARY_DEEP,
    STEP_NOTE: theme.INK_MUTED,
    STEP_FAILED: theme.FAIL,
    STEP_STOPPED: theme.INK_MUTED,
}

#: 步骤行高下界（§1.3/§3：行高 ≥28）
STEP_ROW_MIN_HEIGHT = 28
#: 行首语义图标的边长（16 单位图标画在 13px 上，与 12px 步骤文字同高）
STEP_ICON_SIZE = 13
#: 「取消」药丸的高度（圆角 11 = 半高；Qt 不把 999 裁剪成圆）
STEP_CANCEL_HEIGHT = 22
#: 「取消」药丸的宽度与步骤行内的间距（量首选宽度时要一起算进去）
STEP_CANCEL_WIDTH = 46
STEP_ROW_SPACING = 7

#: 水线填充动画时长（§1.6：只有"好消息"做动画；失败/停下是 0ms）
WATERLINE_MS = 220


def step_icon_name(line: str) -> str:
    """一行播报对应的语义图标名（认不出的前缀落到通用工具箱图标）。"""
    glyph, _body = split_step_glyph(line)
    return STEP_ICON_NAMES.get(glyph, "tools")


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


def line_is_step(line: str) -> bool:
    """这一行 `activity` 是不是**步骤播报**（重开旧会话时用它把两类行分回去）。

    判据只有两条，都是原文里的既成事实：行首带播报 glyph，或者 `step_kind` 认得出
    它是失败/停下/进行中（面板的 `fail()` / `stopped()` 写的那两句没有 glyph）。
    认不出来的行交给思考面板——不猜、不丢。
    """
    glyph, _body = split_step_glyph(line)
    if glyph:
        return True
    return step_kind(line) != STEP_NOTE


class _StepNode(QWidget):
    """时间线的一个节点：标记 + **属于自己那一行**的上下两截竖线。

    竖线画在节点里（而不是由 StepBar 统一画）是有原因的：行高由布局稍后算出，
    在 StepBar 层画线会拿到"还没排好"的坐标；节点自己画则跟着行一起重绘，
    首行不画上半、末行不画下半，行紧贴就是一条连续的线。
    """

    #: 节点列宽（规格 §3 步骤区：16px 节点）
    WIDTH = 16
    #: 节点圆心距行顶的距离（行高 ≥28，圆心落在行中线）
    CENTER_Y = 14.0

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
        self._colors = {kind: QColor(value) for kind, value in _STEP_COLORS.items()}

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
            # 记录/未开始：**空环**（不是实心点——它没有"做完了"的意思）
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(theme.BORDER_STRONG), 1.2))
            painter.drawEllipse(QPointF(center_x, center_y), 2.8, 2.8)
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

    def __init__(self, parent=None, *, on_cancel=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self._lines: list[str] = []
        self._steps: list[dict] = []
        self._rows: list[QWidget] = []
        self._collapsed = False
        self._finalized = False
        self._on_cancel = on_cancel
        self._icon_icons: dict[tuple[str, str], object] = {}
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

    def cancel_extra(self) -> int:
        """进行中那一行右侧「取消」占掉的宽度（`natural_width` 要一起算，否则会折行）。"""
        if not callable(self._on_cancel):
            return 0
        if not any(step["kind"] == STEP_RUNNING for step in self._steps):
            return 0
        return STEP_CANCEL_WIDTH + STEP_ROW_SPACING

    # ---- 折叠 ------------------------------------------------------------
    def collapsed(self) -> bool:
        return self._collapsed

    def summary_text(self) -> str:
        """终态折叠后的那一句：只有「N 步 ›」（状态由卡头签说，不在这里重复）。"""
        return f"{len(self._steps)} 步 ›"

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
            row.setMinimumHeight(STEP_ROW_MIN_HEIGHT)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(7)
            node = _StepNode(kind, row, first=index == 0, last=index == total - 1)
            row_layout.addWidget(node, 0)
            # 行首 glyph 的**同语义矢量图标**：emoji 只做分类，不上屏
            icon_name = step_icon_name(step.get("glyph") or step["text"])
            row.setProperty("icon-name", icon_name)
            icon = QLabel(row)
            icon.setObjectName("assistant-step-icon")
            icon.setFixedSize(STEP_ICON_SIZE, STEP_ICON_SIZE)
            icon.setPixmap(self._step_icon(icon_name, kind, icon))
            icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row_layout.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)
            text = QLabel(step["text"], row)
            text.setObjectName("assistant-step-text")
            text.setProperty("kind", kind)
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(text, 1)
            if kind == STEP_RUNNING and callable(self._on_cancel):
                # 当前步右侧的「取消」：这一轮就这一个入口，不另开第二个停止键
                cancel = QPushButton("取消", row)
                cancel.setObjectName("assistant-step-cancel")
                cancel.setFixedHeight(STEP_CANCEL_HEIGHT)
                cancel.setCursor(Qt.CursorShape.PointingHandCursor)
                cancel.setAutoDefault(False)
                cancel.setAccessibleName("取消这一步（停止这一轮）")
                cancel.clicked.connect(self._on_cancel)
                row_layout.addWidget(cancel, 0, Qt.AlignmentFlag.AlignVCenter)
            self._rows_layout.addWidget(row)
            self._rows.append(row)
        self.update()

    def _step_icon(self, name: str, kind: str, host: QWidget):
        """按当前色覆色一枚语义图标（同色同名的图标复用一份 QPixmap）。"""
        key = (name, kind)
        cached = self._icon_icons.get(key)
        if cached is not None:
            return cached
        color = _STEP_COLORS.get(kind, theme.INK_MUTED)
        pixmap = tinted_icon(host, name, color, STEP_ICON_SIZE).pixmap(
            QSize(STEP_ICON_SIZE, STEP_ICON_SIZE))
        self._icon_icons[key] = pixmap
        return pixmap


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


class WaterLine(QWidget):
    """卡片左内缘 3px 的**水线**：轨道 + 随完成度上涨的填充。

    这是规格里"水面"的那一笔（§0 独特性 2）：不读文字也能看出这一轮做到哪儿了。
    三条纪律：

    1. **只重绘 3px**：控件自身只有 3px 宽，任何 `update()` 都碰不到卡片其它区域；
    2. **坏消息不做动画**：完成/进行中 220ms OutCubic，失败与停下 0ms（§1.6）；
    3. 颜色同源：轨道恒为 `PRIMARY_SOFT`；进行中 `PRIMARY`、完成 `SUCCESS`、
       失败 `FAIL`、被停下是 `BORDER_STRONG` 虚线（"停了"既不是完成也不是故障）。
    """

    WIDTH = 3
    #: 上下各让 10px：卡片圆角 12，水线要整段落在那段圆弧以内（不啃到圆角）
    INSET = 10

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-waterline")
        self.setFixedWidth(self.WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._ratio = 0.0
        self._target = 0.0
        self._mode = STATE_STREAMING
        self._animation = QPropertyAnimation(self, b"fill", self)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.setDuration(theme.motion_ms(WATERLINE_MS))

    # ---- 动画接缝（QPropertyAnimation 只认 Qt 属性） ----------------------
    def _get_fill(self) -> float:
        return self._ratio

    def _set_fill(self, value: float) -> None:
        clamped = max(0.0, min(1.0, float(value)))
        if abs(clamped - self._ratio) < 1e-4:
            return
        self._ratio = clamped
        self.update()

    fill = Property(float, _get_fill, _set_fill)

    # ---- 状态 ------------------------------------------------------------
    def set_progress(self, ratio: float, mode: str = STATE_STREAMING) -> None:
        """设定目标比例与终态（同一个调用里换色 + 决定要不要动画）。"""
        self._target = max(0.0, min(1.0, float(ratio)))
        self._mode = str(mode or STATE_STREAMING)
        duration = self.duration_ms(self._mode)
        self._animation.stop()
        if duration <= 0:
            self._set_fill(self._target)
            self.update()
            return
        self._animation.setDuration(duration)
        self._animation.setStartValue(self._ratio)
        self._animation.setEndValue(self._target)
        self._animation.start()

    def progress_ratio(self) -> float:
        """**目标**比例（判据读它：不受动画帧影响）。"""
        return self._target

    def mode(self) -> str:
        return self._mode

    def duration_ms(self, mode: str | None = None) -> int:
        state = self._mode if mode is None else str(mode)
        if state in (STATE_FAILED, STATE_STOPPED):
            return 0
        return theme.motion_ms(WATERLINE_MS)

    def easing_name(self) -> str:
        return self._animation.easingCurve().type().name

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self.WIDTH), float(self.height()))
        radius = float(self.WIDTH) / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.PRIMARY_SOFT))
        painter.drawRoundedRect(rect, radius, radius)
        if self._mode in (STATE_FAILED, STATE_STOPPED):
            # 终态是"这一轮到此为止"：整条上色（比例只在进行中表示"做到哪儿"）
            covered = rect.height()
        else:
            covered = rect.height() * self._ratio
        if covered > 0.5:
            filled = QRectF(0.0, rect.height() - covered, float(self.WIDTH), covered)
            if self._mode == STATE_STOPPED:
                # 被停下：虚线（不是完成，也不是失败）
                pen = QPen(QColor(theme.BORDER_STRONG), 1.0, Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawLine(QPointF(rect.center().x(), rect.top()),
                                 QPointF(rect.center().x(), rect.bottom()))
            else:
                color = QColor(theme.SUCCESS if self._mode == STATE_DONE else theme.PRIMARY)
                if self._mode == STATE_FAILED:
                    color = QColor(theme.FAIL)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawRoundedRect(filled, radius, radius)
        painter.end()


#: 交付单三行的键与标签（顺序即上屏顺序）。
FACT_ROWS = (
    ("changed", "动了什么"),
    ("unchanged", "没动什么"),
    ("next", "下一步"),
)


class DeliveryFacts(QWidget):
    """工作单的三行交付语：动了什么 / 没动什么 / 下一步。

    规格 §0 把这三行列为"独特性只放在这里"的第一条：读不懂 diff 的人靠它知道这一轮
    到底动了没动。纪律是**只放能可靠拿到的事实**——取不到的那一行整行不显示，
    不猜、不编、不写"一切安全"。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-facts")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self._label_width = theme.FACT_LABEL_WIDTH
        self._rows: dict[str, tuple[QWidget, QLabel, QLabel]] = {}
        for key, title in FACT_ROWS:
            row = QWidget(self)
            row.setObjectName("assistant-fact-row")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            name = QLabel(title, row)
            name.setObjectName("assistant-fact-name")
            name.setFixedWidth(self._label_width)
            value = QLabel("", row)
            value.setObjectName("assistant-fact-value")
            value.setWordWrap(True)
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(name, 0)
            row_layout.addWidget(value, 1)
            layout.addWidget(row)
            row.hide()
            self._rows[key] = (row, name, value)
        self.hide()

    def set_facts(self, values, *, label_width: int | None = None) -> None:
        """按 (键 → 内容) 刷新；内容为空的行整行收掉。"""
        if label_width:
            self._label_width = int(label_width)
        shown = 0
        for key, _title in FACT_ROWS:
            row, name, value = self._rows[key]
            text = str((values or {}).get(key, "") or "").strip()
            name.setFixedWidth(self._label_width)
            value.setText(text)
            row.setVisible(bool(text))
            shown += 1 if text else 0
        self.setVisible(bool(shown))

    def rows(self) -> list[tuple[str, str]]:
        """当前**可见**的行（按上屏顺序）：`[(标签, 内容), ...]`。"""
        out: list[tuple[str, str]] = []
        for key, title in FACT_ROWS:
            row, _name, value = self._rows[key]
            if not row.isHidden() and value.text().strip():
                out.append((title, value.text().strip()))
        return out


class AssistantBubble(QWidget):
    """助手面板里的一格消息：用户是蓝底右对齐，助手是白卡+桌宠头像左对齐。

    用户：`PRIMARY_DEEP` 块面 + 白字、无重边、上限 500，右缘贴内容轴。
    助手（承重决定 D1：**一轮一张卡，头像在卡头左端**）：白卡（边 `BORDER`、
    radius 12）贴内容轴；卡头是 28px 桌宠头像 + 名称 + 状态签；卡左内缘一条 3px
    水线；卡内依次是：结论/细节（仅失败/停下）→ 交付单三行 → 技术详情 → 重试/复制
    → 思考折叠 → 步骤时间线 → 正文 → 执行卡。
    """

    #: 用户点了「重试」：面板据此把上一条用户消息重发一遍（不新增网络层）
    retry_requested = Signal()

    def __init__(self, role: str, text: str = "", parent=None, *, pet_window=None,
                 config=None, on_cancel=None, on_open_log=None, clock=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self._conclusion = ""
        self._detail = ""
        self._file_fact = ""
        self._on_cancel = on_cancel
        #: 卡头 `⋯` 菜单里的「打开记录」：由面板注入（没有入口时这一项不显示）
        self._on_open_log = on_open_log
        #: 用时的事实来源：起止都用同一个时钟（可注入，测试才好确定地推进）
        self._clock = clock or time.monotonic
        self._started_at = float(self._clock()) if role == ROLE_ASSISTANT else 0.0
        self._elapsed_s: float | None = None
        self._label_width = theme.FACT_LABEL_WIDTH
        #: 是否已经**落到终态**（`set_state` 收到 done/failed/stopped）。构造时的默认
        #: `_state` 也是 done，但那不是"做完了"，所以水线不能因此满格。
        self._settled = False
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

        # 头像**在卡里**（D1）：整张卡贴内容轴，左缘因此永远齐；用户那侧没有头像。
        self.avatar = None
        if self.role == ROLE_USER:
            self._row.addStretch(1)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
        else:
            self.avatar = PetAvatar(
                AVATAR_MESSAGE, self.surface, pet_window=pet_window, config=config)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addStretch(1)

        self._layout = QVBoxLayout(self.surface)
        if self.role == ROLE_USER:
            self._layout.setContentsMargins(14, 10, 14, 10)
        else:
            # 卡片上下内边距统一 14（复审 P0-2）
            self._layout.setContentsMargins(14, 14, 14, 14)
        self._layout.setSpacing(7)

        # 卡左内缘的水线：不进布局，按卡片尺寸贴边（见 `_place_waterline`）
        self.waterline = None
        if self.role == ROLE_ASSISTANT:
            self.waterline = WaterLine(self.surface)
            self.waterline.set_progress(0.0, STATE_STREAMING)
            self.surface.installEventFilter(self)

        self.role_label = None
        self.state_tag = None
        self.elapsed_label = None
        self.head = None
        self.menu_button = None
        self.thinking = None
        self.steps = None
        self.conclusion_label = None
        self.detail_label = None
        self.copy_button = None
        self.facts = None
        if self.role == ROLE_ASSISTANT:
            # 卡头 44px（§3）：头像 28 + 名称 13/600 + 状态签 + 用时（等宽数字），
            # 右侧是「N 步 ›」（`StepBar` 的折叠摘要在下面被搬进来）与 `⋯` 菜单。
            self.head = QWidget(self.surface)
            self.head.setObjectName("assistant-bubble-head")
            self.head.setFixedHeight(CARD_HEAD_HEIGHT)
            head = QHBoxLayout(self.head)
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            head.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignVCenter)
            self.role_label = QLabel(ROLE_LABEL, self.head)
            self.role_label.setObjectName("assistant-role")
            self.state_tag = QLabel("", self.head)
            self.state_tag.setObjectName("assistant-bubble-state")
            self.state_tag.setProperty("state", self._state)
            self.state_tag.setFixedHeight(theme.TAG_HEIGHT)
            self.state_tag.hide()
            head.addWidget(self.role_label, 0)
            head.addWidget(self.state_tag, 0)
            head.addStretch(1)
            # 用时：只在终态出现（进行中"还没有用时"这个事实，不跑秒表也不猜）
            self.elapsed_label = QLabel("", self.head)
            self.elapsed_label.setObjectName("assistant-bubble-elapsed")
            self.elapsed_label.setFont(self._elapsed_font())
            self.elapsed_label.hide()
            head.addWidget(self.elapsed_label, 0, Qt.AlignmentFlag.AlignVCenter)
            # 「N 步 ›」的落点：`StepBar` 造好之后再把它的 toggle 搬进这里
            self._head_steps = QWidget(self.head)
            self._head_steps.setObjectName("assistant-bubble-steps-host")
            self._head_steps_layout = QHBoxLayout(self._head_steps)
            self._head_steps_layout.setContentsMargins(0, 0, 0, 0)
            self._head_steps_layout.setSpacing(0)
            head.addWidget(self._head_steps, 0, Qt.AlignmentFlag.AlignVCenter)
            self.menu_button = QPushButton("⋯", self.head)
            self.menu_button.setObjectName("assistant-card-menu")
            self.menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.menu_button.setAutoDefault(False)
            self.menu_button.setFlat(True)
            self.menu_button.setFixedSize(CARD_MENU_SIZE, CARD_MENU_SIZE)
            self.menu_button.setAccessibleName("这一轮的更多操作")
            self.menu_button.clicked.connect(self._show_card_menu)
            head.addWidget(self.menu_button, 0, Qt.AlignmentFlag.AlignVCenter)
            self._layout.addWidget(self.head)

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

            # 工作单三行交付语（动了什么 / 没动什么 / 下一步）：只放拿得到的事实
            self.facts = DeliveryFacts(self.surface)
            self._layout.addWidget(self.facts)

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
            self.steps = StepBar(self.surface, on_cancel=self._cancel_turn)
            self._layout.addWidget(self.steps)
            # 终态折叠成的那一句「N 步 ›」属于**卡头**（§3），不属于正文：把它搬上去。
            # 行与行仍然留在 `self.steps` 里（展开/折叠的显示逻辑不动）。
            self._head_steps_layout.addWidget(self.steps.toggle)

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

    # ---- 卡头：用时 / ⋯ 菜单 ---------------------------------------------
    @staticmethod
    def _elapsed_font() -> QFont:
        """用时用**等宽数字**（`12` 号，与辅助文字同高，但数字列不会左右跳）。"""
        font = QFont(theme.mono_family())
        font.setPixelSize(theme.AUX_PX)
        return font

    def elapsed_text(self) -> str:
        """「用时」那一格的事实（终态才有；短于一秒不显示——"0 秒"是噪声不是事实）。"""
        if self._elapsed_s is None:
            return ""
        seconds = int(round(self._elapsed_s))
        if seconds < 1:
            return ""
        if seconds < 60:
            return f"{seconds} 秒"
        return f"{seconds // 60} 分 {seconds % 60} 秒"

    def _sync_elapsed(self) -> None:
        if self.elapsed_label is None:
            return
        text = self.elapsed_text()
        self.elapsed_label.setText(text)
        self.elapsed_label.setVisible(bool(text))

    def _settle_elapsed(self) -> None:
        """落到终态：把"这一轮跑了多久"钉成一个事实（之后不再变）。"""
        if self._elapsed_s is None and self.role == ROLE_ASSISTANT:
            self._elapsed_s = max(0.0, float(self._clock()) - self._started_at)
        self._sync_elapsed()

    def build_card_menu(self, parent=None):
        """卡头 `⋯` 的菜单：复制结论 / 重试 / 打开记录。

        三项都有**真后端**：复制结论走剪贴板、重试走 `retry_requested`（面板把上一条
        用户消息重发一次）、打开记录走面板注入的 `on_open_log`。没有入口的项不显示
        （`on_open_log` 为空时整项不出现），不做"看起来能点但其实没有落点"的假菜单。
        """
        from PySide6.QtWidgets import QMenu

        menu = QMenu(parent or self)
        menu.setObjectName("assistant-card-menu-popup")
        copy_action = menu.addAction(
            tinted_icon(menu, "copy", theme.INK, 14), "复制结论")
        copy_action.setEnabled(bool(self.details_text().strip()))
        copy_action.triggered.connect(lambda _checked=False: self.copy_conclusion())
        retry_action = menu.addAction(
            tinted_icon(menu, "retry", theme.INK, 14), "重试")
        retry_action.setEnabled(self._state == STATE_FAILED)
        retry_action.triggered.connect(lambda _checked=False: self.retry_requested.emit())
        if callable(self._on_open_log):
            open_action = menu.addAction(
                tinted_icon(menu, "todo", theme.INK, 14), "打开记录")
            open_action.triggered.connect(
                lambda _checked=False: self._on_open_log())
        return menu

    def _show_card_menu(self) -> None:
        menu = self.build_card_menu(self.window())
        button = self.menu_button
        if button is None:
            return
        menu.exec(button.mapToGlobal(QPoint(0, button.height())))
        menu.deleteLater()

    def copy_conclusion(self) -> bool:
        """把这一轮的结论（含未改动说明与详情）写进剪贴板；没有内容就不动剪贴板。"""
        text = self.details_text().strip()
        if not text:
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(text)
        return True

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
            # 步骤行前面还有节点列 + 语义图标 + 两段间距，量宽度时要一起算进去
            lines += [step_display_text(line) for line in self.steps.lines()
                      if line.strip()]
            step_extra = (_StepNode.WIDTH + STEP_ICON_SIZE + STEP_ROW_SPACING * 2
                          + self.steps.cancel_extra() + 6)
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

    def apply_available_width(self, available: int, *, compact: bool = False) -> None:
        """按消息区的可用宽度夹一遍：上限取 `min(角色上限, 可用宽度)`。

        **内容宽度在这里重算**：`QLabel` 的字体来自 QSS，构造那一刻还没 polish，
        `QFontMetrics` 拿到的是应用默认字号——用那份量出来的宽度偏小，一句短消息会
        被折成两行。头像在卡里（D1），所以不再为头像列预留宽度。

        `compact` 是 860 档：交付单的标签列从 56 收到 48（§2 的 860 档取舍）。
        """
        self._available_width = max(int(available), 0)
        self._label_width = (
            theme.FACT_LABEL_WIDTH_COMPACT if compact else theme.FACT_LABEL_WIDTH)
        if self.facts is not None:
            self.facts.set_facts(self._fact_values(), label_width=self._label_width)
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
        return _workbench_html(text)

    # ---- 状态行 ----------------------------------------------------------
    def add_step(self, line: str) -> None:
        if self.steps is None:
            return
        self.steps.add_line(line)
        self._sync_waterline()
        self._refresh_width_floor()

    def steps_text(self) -> str:
        return self.steps.text() if self.steps is not None else ""

    def restore_steps(self, lines) -> None:
        """重开旧会话时把落盘的步骤行装回卡里（并收成终态的样子）。

        落盘口径见面板的 `_bubble_records`：终态那次保存把步骤行一起写进
        `message.activity`。所以这里能**如实**还原三件事——步骤行（含 glyph 原文）、
        折叠摘要「N 步 ›」、按完成步数算出的水线；拿不到行时什么都不做（不编）。
        """
        if self.steps is None:
            return
        for line in lines or ():
            self.add_step(line)
        if not self.steps.lines():
            return
        final = self._state in (STATE_DONE, STATE_FAILED, STATE_STOPPED)
        self.steps.collapse(final=final)
        if not self._file_fact:
            self._file_fact = file_fact(self.steps.lines())
        self._sync_facts()
        self._sync_waterline()
        self._refresh_width_floor()

    # ---- 执行卡片 --------------------------------------------------------
    def add_exec_card(self, widget) -> None:
        """`ExecCardPresenter` 的回调落点（它有归属过滤与 100ms 节流）。"""
        self._exec_layout.addWidget(widget)
        self.exec_host.show()

    # ---- 终态 ------------------------------------------------------------
    def set_state(self, state: str) -> None:
        self._state = str(state)
        if self._state in (STATE_DONE, STATE_FAILED, STATE_STOPPED):
            self._settled = True
            # 终态 = "这一轮跑了多久"成了事实：卡头那一格在这里钉住，之后不再变
            self._settle_elapsed()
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
        self._sync_waterline()

    def state(self) -> str:
        return self._state

    def alignment(self) -> str:
        """这一行的对齐侧（``"left"`` / ``"right"``）：给行为测试与视觉自审读。"""
        return "right" if self.role == ROLE_USER else "left"

    def width_cap(self) -> int:
        """这一格的角色宽度上限（用户 500 / 助手 600）；实际宽度还会被可用宽度夹低。"""
        return self._max_width

    # ---- 水线 ------------------------------------------------------------
    def _sync_waterline(self) -> None:
        """把「完成步 / 总步」与终态交给水线（终态由 `set_state` 触发）。

        比例按步骤算；**已经落到 done** 的卡片是满格（做完了就是做完了）。失败与停下
        保留"做到哪儿"的比例——不假装做完，也不假装没做。
        """
        if self.waterline is None:
            return
        steps = self.steps.steps() if self.steps is not None else []
        done = sum(1 for step in steps
                   if self._display_step_kind(step) == STEP_OK)
        if self._state == STATE_DONE and self._settled:
            ratio = 1.0
        else:
            ratio = (done / len(steps)) if steps else 0.0
        self.waterline.set_progress(ratio, self._state)
        self._place_waterline()

    def _display_step_kind(self, step: dict) -> str:
        return self.steps._display_kind(step) if self.steps is not None else ""

    def _place_waterline(self) -> None:
        """水线贴卡片左内缘：1px 描边之内、上下各让 10px（不进布局）。"""
        if self.waterline is None:
            return
        height = max(0, self.surface.height() - WaterLine.INSET * 2)
        self.waterline.setGeometry(1, WaterLine.INSET, WaterLine.WIDTH, height)
        self.waterline.raise_()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        if obj is self.surface and event.type() == event.Type.Resize:
            self._place_waterline()
        return super().eventFilter(obj, event)

    # ---- 交付单三行 ------------------------------------------------------
    def _fact_values(self) -> dict[str, str]:
        """三行的当前内容（取不到的键是空串，`DeliveryFacts` 会把整行收掉）。

        - `changed`：步骤里**已经完成**的写类动作计数（"正在写"不算完成）；
        - `unchanged`：既有的 `file_fact()`，但上面那行已经说过就不再重复；
        - `next`：结论（没有结论时用正文）的最后一句是问句时原样给出。
        """
        steps = self.steps.steps() if self.steps is not None else []
        unchanged = self._file_fact
        if self.file_fact_label is not None and not self.file_fact_label.isHidden():
            unchanged = ""       # 独立的「未改动说明」已经在上面显示过一遍
        return {
            "changed": changed_fact(steps),
            "unchanged": unchanged if "没有被改动" in unchanged else "",
            "next": next_step_fact(self._conclusion or self._raw),
        }

    def _sync_facts(self) -> None:
        if self.facts is not None:
            self.facts.set_facts(self._fact_values(), label_width=self._label_width)

    def sync_facts(self) -> None:
        """按当前已有的证据重算三行交付语（重开旧会话时由面板调一次）。"""
        self._sync_facts()

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)
        if self.thinking is not None:
            self.thinking.finish()
        if self.steps is not None:
            self.steps.collapse()
        self.set_state(STATE_DONE)
        if not self._file_fact and self.steps is not None:
            # 成功的一轮也要能说"没动什么"：`file_fact` 只看真实播报过的步骤，
            # 拿不到依据时它自己返回空串（那就整行不显示，不编）。
            self._file_fact = file_fact(self.steps.lines())
        self._sync_facts()

    def fail(self, reason: str) -> None:
        """失败/被拒：结论 + 未改动说明 + 折叠的技术细节（原文不美化、不截断）。"""
        if self.thinking is not None:
            self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        # 先记下"失败之前"的步骤：这一行本身不该算进"调没调过工具"的判断里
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
        self._sync_waterline()
        self._sync_facts()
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
        self._sync_waterline()
        self._sync_facts()
        self._refresh_width_floor()

    def _cancel_turn(self) -> None:
        """当前步右侧的「取消」：只转交给面板的停止入口（不在这里猜状态）。"""
        if callable(self._on_cancel):
            self._on_cancel()


#: 播报 glyph 的读写分类见文件上方的 `_READ_ONLY_GLYPHS` / `_WRITE_GLYPHS`
#: （与步骤图标表放在一处，守卫要求两张表同源）。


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


def _glyph_action_labels() -> dict[str, str]:
    """glyph → 动作名（从 `agent_progress.TOOL_SPECS` 派生，不另立第二张表）。

    一个 glyph 对应多个动作名时（`📁` = 读取文件/查看目录，`🧠` = 记住/忘掉）认不出
    究竟是哪个，于是**不给名字**——交付单宁可少说一句，也不替用户猜动作。
    """
    seen: dict[str, set[str]] = {}
    for spec in TOOL_SPECS.values():
        seen.setdefault(spec.glyph, set()).add(spec.label)
    return {glyph: labels.pop() for glyph, labels in seen.items() if len(labels) == 1}


_GLYPH_ACTION_LABELS = _glyph_action_labels()


def changed_fact(steps) -> str:
    """「动了什么」：只数**已经完成**的写类动作（读类不算、进行中的"正在写"不算）。

    这是交付单里唯一能可靠拿到的"做了多少"：动作名来自 `_GLYPH_ACTION_LABELS`，
    认不准的只计次数（"另有 1 步看不出具体动作"），不编动作名。
    """
    named: list[str] = []
    unknown = 0
    for step in steps or ():
        if str(step.get("kind", "")) != STEP_OK:
            continue
        glyph = str(step.get("glyph") or "")
        if glyph not in _WRITE_GLYPHS:
            continue
        label = _GLYPH_ACTION_LABELS.get(glyph, "")
        if label:
            named.append(label)
        else:
            unknown += 1
    total = len(named) + unknown
    if not total:
        return ""
    counts: dict[str, int] = {}
    for label in named:
        counts[label] = counts.get(label, 0) + 1
    parts = [f"{label} {count} 次" for label, count in counts.items()]
    tail = f"，另有 {unknown} 步看不出具体动作" if unknown else ""
    if not parts:
        return f"动了 {total} 次{tail}。"
    return f"动了 {total} 次：{'、'.join(parts)}{tail}。"


def next_step_fact(text: str) -> str:
    """「下一步」：只在最后一句是**问句**（`？` / `吗?`）时显示。

    问句原样给出（不改写、不补全"要不要"），不是问句就整行不显示——这一步之后该做
    什么由用户决定，助手不替他写。
    """
    body = str(text or "").strip()
    if not body:
        return ""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return ""
    last_line = lines[-1]
    sentences = [part for part in re.split(r"(?<=[。！？?!])", last_line) if part.strip()]
    last = (sentences[-1] if sentences else last_line).strip()
    if last.endswith(("？", "?", "吗?")):
        return last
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
        # 卡片高 96（§3）：文字块在卡内**垂直居中**，上下各留一段，卡才不会头重脚轻
        copy.addStretch(1)
        copy.addWidget(self.title_label)
        copy.addWidget(self.detail_label)
        copy.addStretch(1)
        self.chevron = Chevron(14, self, color=theme.PRIMARY)
        layout.addWidget(self.icon_block, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(copy, 1)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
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


#: 意图卡横排所需的**可用宽度**：三张卡的最小可读宽 180 + 两个 12 的间距。
#: 判据按"卡片真正拿到的宽度"比（空态宽 − 左右内容轴 32×2），而不是窗口宽度：
#: 实测 940 档可用 630、860 档可用 570，都 ≥ 564，所以两档都是横排；窄到 563
#: 以下才改竖排（避免三张卡把文字挤成两行）。抽屉是覆盖层、不改主区宽度。
_CARDS_ROW_MIN_WIDTH = 3 * 180 + 2 * 12
#: 意图卡的高度（§3：940 档 202×96 / 860 档 182×96）
INTENT_CARD_HEIGHT = 96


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
        # 内容轴 32（与消息区/状态行/输入区同一条轴）：空态也贴这条线左对齐，
        # 不再是"整体居中 + 下方一大片死区"。
        outer.setContentsMargins(theme.CONTENT_AXIS, 24, theme.CONTENT_AXIS, 24)
        outer.setSpacing(0)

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
            card.setMinimumHeight(INTENT_CARD_HEIGHT)
            card.setMaximumHeight(INTENT_CARD_HEIGHT)
            card.clicked.connect(
                lambda _checked=False, value=title: self.suggestion_picked.emit(value))
            self._cards_layout.addWidget(card, 1)
            self.cards.append(card)
        self._cards_stacked = False
        column.addLayout(self._cards_layout)

        holder = QWidget(self)
        holder.setObjectName("assistant-empty-column")
        holder.setLayout(column)
        holder.setMaximumWidth(760)
        # 卡片列**吃满**可用宽度：三张卡因此按等分铺开（940 → 202、860 → 182）；
        # 列本身仍然贴左边（它从内容轴起排），右边不留一条死带。
        outer.addWidget(holder, 1)
        # 上方不留弹性空间（从顶上开始排），剩余空间全部由底部这一条 stretch 吸收。
        outer.addStretch(1)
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

    def _available_cards_width(self) -> int:
        """卡片那一行真正能用的宽度（空态宽 − 左右内容轴）。"""
        margins = self.layout().contentsMargins()
        return max(0, self.width() - margins.left() - margins.right())

    def _relayout_for(self, available: int) -> None:
        """按**可用宽度**决定横排还是折行（判据见 `_CARDS_ROW_MIN_WIDTH`）。"""
        self._relayout_cards(int(available) < _CARDS_ROW_MIN_WIDTH)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._relayout_for(self._available_cards_width())

    def cards_stacked(self) -> bool:
        """意图卡现在是竖排吗（视觉自审与测试读它）。"""
        return self._cards_stacked

    def suggestion_texts(self) -> list[str]:
        return [card.title() for card in self.cards]
