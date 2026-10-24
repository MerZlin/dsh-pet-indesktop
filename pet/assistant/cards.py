# -*- coding: utf-8 -*-
"""助手的消息容器、头像、步骤条与空态（S4 + 4.5.0 UX 返工）。

为什么自建而不是复制 `pet/chat/widgets.py` 的 `MessageBubble`：那个气泡绑着会话
多选、头像主题色、背景图、历史分页与字符级宽度刷新，助手要的是"任务型"的一格
（结论 + 步骤 + 思考折叠 + 执行卡片）。**能复用的叶子照样复用**：

- Markdown 渲染：`pet/chat/markdown_view.markdown_to_html`（三面统一那一个）；
- 思考折叠：`pet/chat/activity_view.ThinkingPanel`（自带 `safe_reasoning` 凭据闸与
  中性标题「思考中… / 思考过程」）——助手这边把标题里的表情前缀关掉
  （`icons=False`，见 `ThinkingPanel` 的构造参数）；
- 执行卡片：`pet/chat/exec_card.ExecTaskCard`（由 `activity_view.ExecCardPresenter`
  挂进来，本类只提供 `add_exec_card` 这个落点）；
- 确认卡：**不在这里**——授权面只有 `pet/chat/exec_confirm` 一个（同步在
  `exec_runtime` 里接好），助手不许自建授权框。

三条显示纪律：

1. **失败照实显示**：错误码/原因原样上屏，不用可爱词遮盖；
2. **状态行可见**：工具进度不折叠（折叠的是思考）；
3. **不预演**：没发生的结果不显示成已完成。

布局纪律（4.5.0 UX 返工）：消息是**左右对齐的两列**，不是一屏铺满的白卡——
用户消息右对齐（浅 accent 底、无重边框），助手消息左对齐（白底细边 + 22px 头像），
宽度上限分别是 520 / 620。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..chat.activity_view import ThinkingPanel
from ..chat.markdown_view import markdown_to_html

#: 状态行最多留几条（越早的工具进度越没用，留最近的）。
MAX_STEP_LINES = 8

#: 消息**角色**常量（聊天协议的 role，与存储命名空间 `ASSISTANT_NAMESPACE` 是两回事：
#: 前者是 `ChatMessage.role` 的取值，后者是 `sessions/<character_id>/` 的目录名）。
#: 助手包内需要这两个字面量的地方只在这里定义，其它模块引用常量
#: （AST 守卫见 `tests/test_assistant_guards.py`）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

#: 消息格的状态（决定边框/颜色，**不**决定文案）。
STATE_STREAMING = "streaming"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 头像尺寸（顶部 36px；消息格里 22px 的小头像）。
AVATAR_SIZE = 36
BUBBLE_AVATAR_SIZE = 22
#: 空态的主视觉（72px）。
EMPTY_AVATAR_SIZE = 72

#: 消息宽度上限：用户窄一点（左列要留出"这是一句话"的呼吸感），助手宽一点。
USER_MAX_WIDTH = 520
ASSISTANT_MAX_WIDTH = 620
#: 气泡的最小宽度与内边距（算首选宽度用）：一句话也要显得像一块气泡，不是一条柱。
BUBBLE_MIN_WIDTH = 132
BUBBLE_PADDING_X = 26

#: 空态的三个建议（点击只**填入**输入框，不自动发送）。
EMPTY_TITLE = "今天要肥鱼帮你做什么？"
EMPTY_HINT = "说一句就行——它能整理文件、读资料、跑命令、定提醒。"
EMPTY_SUGGESTIONS = ("整理下载文件夹", "读一份资料", "定个提醒")

#: 空态/头像用的品牌素材（鲸蛙）：与聊天窗的加载动画同一张图。
BRAND_IMAGE_NAME = "jingwa.png"

_PIXMAP_CACHE: dict[str, QPixmap] = {}


def brand_pixmap() -> QPixmap:
    """读取品牌头像（鲸蛙）。取不到就返回空 QPixmap——头像缺席绝不许变成故障点。

    优先走既有的 `pet/screen_capture/brand_icons`（同一条 `_MEIPASS` + 仓库根候选
    逻辑）；那个包在裁剪包里可能不在，所以本函数自己留一份候选路径，导入失败时
    照样能取到同一张图。
    """
    if "brand" in _PIXMAP_CACHE:
        return _PIXMAP_CACHE["brand"]
    pixmap = QPixmap()
    try:  # 既有加载器（唯一实现优先）
        from ..screen_capture.brand_icons import load_jingwa

        pixmap = load_jingwa()
    except Exception:  # noqa: BLE001 - 裁剪包里没有那个模块：走下面的本地候选
        pixmap = QPixmap()
    if pixmap.isNull():
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "chat" / BRAND_IMAGE_NAME)
        candidates.append(
            Path(__file__).resolve().parents[2] / "assets" / "chat" / BRAND_IMAGE_NAME)
        for path in candidates:
            if not path.is_file():
                continue
            loaded = QPixmap(str(path))
            if not loaded.isNull():
                pixmap = loaded
                break
    _PIXMAP_CACHE["brand"] = pixmap
    return pixmap


def circular_pixmap(source: QPixmap, size: int) -> QPixmap:
    """把一张图等比缩放并**圆形裁切**成 ``size × size``（抗锯齿）。

    为什么不给 `QLabel` 挂 `border-radius` 就算了：QSS 的圆角只裁控件的背景与边框，
    pixmap 是 `QLabel.paintEvent` 自己画的，照旧铺满整个矩形——圆角会是假的。
    """
    target = QPixmap(size, size)
    target.fill(Qt.GlobalColor.transparent)
    if source.isNull():
        return target
    painter = QPainter(target)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    path = QPainterPath()
    path.addEllipse(QRectF(0, 0, size, size))
    painter.setClipPath(path)
    scaled = source.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    painter.drawPixmap(
        int((size - scaled.width()) / 2), int((size - scaled.height()) / 2), scaled)
    painter.end()
    return target


class AvatarView(QWidget):
    """圆形头像（等比缩放 + 圆形裁切）；图取不到时画一枚朴素的 accent 圆点。"""

    def __init__(self, size: int, parent=None, *, source: QPixmap | None = None) -> None:
        super().__init__(parent)
        self._size = int(size)
        self.setObjectName("assistant-avatar")
        self.setFixedSize(self._size, self._size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._pixmap = circular_pixmap(
            brand_pixmap() if source is None else source, self._size)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(self._size, self._size)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._pixmap.isNull():
            # 没有素材也要有个像样的圆：浅 accent 底 + 无字（不许把图标变成故障点）。
            # 色值取面板的默认鲸鱼蓝：这里刻意不 import panel（panel 反过来 import
            # cards），素材缺席时一枚静态的浅底圆点已经足够。
            color = QColor("#4A5FA8")
            color.setAlpha(38)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(QRectF(0, 0, self._size, self._size))
        else:
            painter.drawPixmap(0, 0, self._pixmap)
        painter.end()


#: 步骤行的语义标记：失败/停止的行走语义色，正常进度走中性灰。
STEP_OK = "ok"
STEP_NOTE = "note"
STEP_FAILED = "failed"
STEP_STOPPED = "stopped"


def step_kind(line: str) -> str:
    """一行步骤的语义（只影响圆点与颜色，**不改文字**）。"""
    text = str(line or "").strip()
    if text.startswith(("失败", "⚠", "被拒")):
        return STEP_FAILED
    if text.startswith("✓"):
        return STEP_OK
    if "未完成" in text and ("停下" in text or "按用户要求" in text):
        return STEP_STOPPED
    return STEP_NOTE


class StepBar(QWidget):
    """轻量步骤条：小圆点 + 一行文字，最多 ``MAX_STEP_LINES`` 行。

    刻意不做成"一整块灰文"：每一行是独立的一行小控件（圆点 + 可换行标签），失败行
    换成「×」并上语义色——原因原文一个字都不改（`step_kind` 只决定标记与颜色）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self._lines: list[str] = []
        self._rows: list[QWidget] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(3)
        self.hide()

    # ---- 数据 ------------------------------------------------------------
    def lines(self) -> list[str]:
        return list(self._lines)

    def text(self) -> str:
        """全部行的纯文本（落盘与断言都用它，不含圆点等装饰）。"""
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
        markers = {
            STEP_OK: "✓",
            STEP_NOTE: "·",
            STEP_FAILED: "×",
            STEP_STOPPED: "·",
        }
        for line in self._lines:
            kind = step_kind(line)
            row = QWidget(self)
            row.setObjectName("assistant-step-row")
            row.setProperty("kind", kind)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)
            marker = QLabel(markers.get(kind, "·"), row)
            marker.setObjectName("assistant-step-marker")
            marker.setProperty("kind", kind)
            marker.setFixedWidth(10)
            marker.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            text = QLabel(line, row)
            text.setObjectName("assistant-step-text")
            text.setProperty("kind", kind)
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row_layout.addWidget(marker, 0)
            row_layout.addWidget(text, 1)
            self._layout.addWidget(row)
            self._rows.append(row)


class AssistantBubble(QWidget):
    """助手面板里的一格消息（用户或助手）——是一**行**，不是一张铺满的白卡。

    结构：``行（本控件）→ 头像（仅助手）+ 气泡 surface``；surface 里是
    正文标签 → 执行卡片宿主 → 步骤条 → 思考折叠面板。思考面板在构造时把两个控件按
    次序挂进 surface 的布局（它刻意不是容器控件，见 `activity_view.ThinkingPanel`）。

    对齐由 `role` 属性决定（QSS 不改布局，对齐在 Qt 布局里做）：
    ``role=user`` → 右对齐、上限 520；``role=assistant`` → 左对齐 + 22px 头像、上限 620。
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

        self.avatar = None
        if self.role == ROLE_ASSISTANT:
            self.avatar = AvatarView(BUBBLE_AVATAR_SIZE, self)
            # 头像跟着气泡顶端对齐（不是垂直居中）：长回复里它要贴着第一行。
            self._row.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addStretch(1)
        else:
            self._row.addStretch(1)
            self._row.addWidget(self.surface, 0, Qt.AlignmentFlag.AlignTop)

        self._layout = QVBoxLayout(self.surface)
        self._layout.setContentsMargins(12, 9, 12, 9)
        self._layout.setSpacing(6)

        # 助手这格不用表情前缀：标题保持中性的「思考中… / 思考过程」。
        self.thinking = ThinkingPanel(
            self.surface, self._layout, self, icons=self.role != ROLE_ASSISTANT)
        # 共享 ThinkingPanel 自带一条**内联**样式表（聊天窗的灰调）。内联样式优先级
        # 高于祖先 QSS，从 `assistant_styles.qss` 改不动它，所以在落点上覆盖一次：
        # 只影响助手这一格，聊天窗一个像素都不动。
        self.thinking.toggle.setStyleSheet(
            "QToolButton#thinking-toggle { border: none; background: transparent;"
            " padding: 1px 0; font-size: 11px; color: #8A9098; text-align: left; }"
            "QToolButton#thinking-toggle:hover { color: #5C6470; }")
        self.thinking.body.setStyleSheet(
            "QLabel#thinking-body { color: #8A9098; font-size: 12px;"
            " border-left: 2px solid #E4E6E0; padding: 1px 0 1px 10px;"
            " margin: 1px 0 4px 0; }")

        # 步骤条排在正文**前面**：先看它做了什么，再看结论（工具进度对用户是过程，
        # 不是附注）。它默认隐藏，一条步骤都还没有时不占位。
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
        # 正文与步骤行都算：失败/被拒的那一格常常**没有正文**（只有原因行），
        # 只看正文会把气泡压到最小宽度，原因被折成一条窄柱。
        lines = [line for line in self._raw.splitlines() if line.strip()]
        lines += [line for line in self.steps.lines() if line.strip()]
        lines = lines or [""]
        widest = max(metrics.horizontalAdvance(line) for line in lines)
        return max(BUBBLE_MIN_WIDTH, int(widest) + BUBBLE_PADDING_X)

    def _refresh_width_floor(self) -> None:
        self._natural = self.natural_width()
        available = getattr(self, "_available_width", 0) or self._natural
        self.apply_available_width(available)

    def apply_available_width(self, available: int) -> None:
        """按消息区的可用宽度夹一遍：上限取 `min(角色上限, 可用宽度 − 头像位)`。

        助手这一行的头像与间距也占宽度，不减掉的话气泡会比可视宽度多出 30px，
        右边缘被裁掉（真机截图里正文最后一列就是被切掉的）。
        """
        self._available_width = max(int(available), 0)
        reserve = (BUBBLE_AVATAR_SIZE + 8) if self.avatar is not None else 0
        cap = self._max_width
        if self._available_width:
            usable = max(BUBBLE_MIN_WIDTH, self._available_width - reserve)
            cap = min(cap, usable)
        self.surface.setMaximumWidth(cap)
        floor = max(BUBBLE_MIN_WIDTH, min(self._natural, cap))
        self.surface.setMinimumWidth(floor)

    def _render(self, text: str) -> str:
        if not text:
            return ""
        if self.role == ROLE_USER:
            # 用户输入按纯文本显示：不让用户贴的 HTML/Markdown 被解释成结构
            return f"<div>{self._plain(text)}</div>"
        return markdown_to_html(text)

    @staticmethod
    def _plain(text: str) -> str:
        from html import escape

        return escape(text).replace("\n", "<br>")

    # ---- 状态行 ----------------------------------------------------------
    def add_step(self, line: str) -> None:
        self.steps.add_line(line)
        # 新的一行可能比正文更宽（失败原因就是这种）：宽度地板跟着重算
        self._refresh_width_floor()

    def steps_text(self) -> str:
        return self.steps.text()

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

    def state(self) -> str:
        return self._state

    def alignment(self) -> str:
        """这一行的对齐侧（``"left"`` / ``"right"``）：给行为测试与视觉自审读。"""
        return "right" if self.role == ROLE_USER else "left"

    def width_cap(self) -> int:
        """这一格的角色宽度上限（用户 520 / 助手 620）；实际宽度还会被可用宽度夹低。"""
        return self._max_width

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)
        self.thinking.finish()
        self.set_state(STATE_DONE)

    def fail(self, reason: str) -> None:
        """失败/被拒：**原样**把原因写在正文下面，不美化、不省略。"""
        self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        self.add_step(f"失败：{line}")

    def stopped(self) -> None:
        self.thinking.finish()
        self.set_state(STATE_STOPPED)
        self.add_step("已按用户要求停下（未完成）")


class AssistantEmptyState(QWidget):
    """空态：一张真正的欢迎面（头像 + 标题 + 一行说明 + 三个建议）。

    建议 chip **只填入输入框，不自动发送**（`suggestion_picked` 交给面板处理）——
    "点一下就替你发出去"是把用户的意图替用户决定了。
    """

    suggestion_picked = Signal(str)

    def __init__(self, parent=None, *, suggestions=EMPTY_SUGGESTIONS) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-empty")
        self._columns = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(10)
        layout.addStretch(1)

        self.avatar = AvatarView(EMPTY_AVATAR_SIZE, self)
        layout.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignHCenter)

        self.title = QLabel(EMPTY_TITLE, self)
        self.title.setObjectName("assistant-empty-title")
        self.title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.title.setWordWrap(True)
        layout.addWidget(self.title)

        self.hint = QLabel(EMPTY_HINT, self)
        self.hint.setObjectName("assistant-empty-hint")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        self.chips: list[QPushButton] = []
        for text in suggestions:
            chip = QPushButton(text, self)
            chip.setObjectName("assistant-suggestion")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setAutoDefault(False)
            chip.setDefault(False)
            chip.clicked.connect(
                lambda _checked=False, value=text: self.suggestion_picked.emit(value))
            self.chips.append(chip)
        # 建议 chip 的排列跟着可用宽度走：宽了横排（保持自然宽度、整体居中），窄了
        # 竖排（否则三枚 chip 的最小宽度之和会把窗口最小宽度顶出去）。
        self._chip_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._chip_layout.setContentsMargins(0, 0, 0, 0)
        self._chip_layout.setSpacing(8)
        self._chip_layout.addStretch(1)
        for chip in self.chips:
            self._chip_layout.addWidget(chip)
        self._chip_layout.addStretch(1)
        self._chips_stacked = False
        layout.addLayout(self._chip_layout)
        layout.addStretch(2)

    # ---- 自适应：窄的时候建议改成竖排，免得把窗口最小宽度顶大 -----------------
    def _relayout_chips(self, stacked: bool) -> None:
        stacked = bool(stacked)
        if stacked == self._chips_stacked:
            return
        self._chips_stacked = stacked
        self._chip_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if stacked
            else QBoxLayout.Direction.LeftToRight)
        for chip in self.chips:
            self._chip_layout.setAlignment(
                chip, Qt.AlignmentFlag.AlignHCenter if stacked else Qt.AlignmentFlag(0))
        # 横排时两端的弹性让整组居中；竖排时不要用同一份弹性（会撑出大片空白）
        self._chip_layout.setStretch(0, 0 if stacked else 1)
        self._chip_layout.setStretch(self._chip_layout.count() - 1, 0 if stacked else 1)
        self.updateGeometry()

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        """空态的最小宽度不按三枚 chip 之和算。

        `QStackedWidget` 的最小宽取所有页（含隐藏页）的最大值：不这样收口，抽屉
        一打开就会把主区顶出窗口（实测 380 的抽屉被挤出 35px）。窄的时候 chip 自己
        会改成竖排，所以这里给一个宽松的下界。
        """
        return QSize(176, 140)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._relayout_chips(self.width() < 340)

    def chips_stacked(self) -> bool:
        """建议 chip 现在是竖排吗（视觉自审与测试读它）。"""
        return self._chips_stacked

    def suggestion_texts(self) -> list[str]:
        return [chip.text() for chip in self.chips]
