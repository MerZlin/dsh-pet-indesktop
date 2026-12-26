# -*- coding: utf-8 -*-
"""输入栏上方活动坞（`background` 槽）里后台服务的状态、日志和操作；列表只由既有回合或
操作事件刷新。"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from functools import partial

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPolygon, QTextBlockFormat, QTextCursor
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QVBoxLayout,
)

from . import offthread
from . import theme
from .status_words import status_word
from .activity_dock import (
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_STOPPED,
    ActivityHeader,
    ActivitySection,
    DisclosureButton,
    StatusGlyph,
)

PANEL_OBJECT = "assistant-background-services"
#: 标题行那几个字（服务名不在这里枚举：命令只出现在各自那一行，屏上只有一份）。
HEADER_TITLE = "后台服务"
ROW_OBJECT = "assistant-background-row"
ROW_BUTTON_OBJECT = "assistant-background-button"
STATE_TEXT = {state: status_word(state) for state in ("running", "exited", "stopped")}
_STOP_REASONS = {
    "turn_end": "本轮已结束",
    "session_end": "对话已结束",
    "user_stop": "你已停止这个服务",
    "timeout": "运行超时",
}
STATUS_COLORS = {"●": theme.INLINE_ACTIVE, "✓": theme.INLINE_META, "✕": theme.INLINE_FAILURE,
                 "○": theme.INLINE_META, "■": theme.INLINE_META}
ROW_HEIGHT = theme.ACTION_ROW_HEIGHT
#: 行内状态图形与命令之间的间隙（与卡片内的 8px 节奏同一个数）
ROW_GLYPH_GAP = 8
RETAIN_TEXT = "保留运行"
STOP_TEXT = "停止"
ACTION_NOTE_MAX = 200
#: 明细块标签列的固定宽（像素）：所有行共用这一列，值因此从同一个左边界起排。
INLINE_FIELD_LABEL_WIDTH = 72
#: 后台 RPC 的两种结局（投递载荷里只带它们与纯数据，不带调用方对象）。
KIND_REFRESH = "refresh"
KIND_ACTION = "action"

log = logging.getLogger(__name__)


class InlineText(QLabel):
    def __init__(self, parent):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        with QPainter(self) as painter:
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class InlineDisclosure(DisclosureButton):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("assistant-inline-disclosure")
        self.setFixedHeight(ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self._caret_direction = ""

    def set_caret_direction(self, direction: str) -> None:
        """行尾折叠标记方向（"right" 收起 / "down" 展开 / "" 不画）。"""
        direction = direction if direction in ("right", "down") else ""
        if direction != self._caret_direction:
            self._caret_direction = direction
            self.update()

    def caret_direction(self) -> str:
        """当前折叠标记方向（用例读它，不读字符）。"""
        return self._caret_direction

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        arrow = option.text[:1]
        if arrow in ("▸", "▾"):
            option.text = ""
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        if arrow in ("▸", "▾"):
            center = self.height() // 2
            points = ((2, -4), (2, 4), (7, 0)) if arrow == "▸" else ((1, -2), (9, -2), (5, 3))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.INLINE_MUTED))
            painter.drawPolygon(QPolygon([QPoint(x, center + y) for x, y in points]))
            rect = self.contentsRect().adjusted(16, 0, 0, 0)
            text = self.fontMetrics().elidedText(self.text()[2:], Qt.TextElideMode.ElideRight, rect.width())
            painter.setPen(self.palette().buttonText().color())
            painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        if self._caret_direction:
            self.paint_trailing_caret(painter, self._caret_direction == "down")


class InlineDetails(QFrame):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("assistant-inline-details")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 6, 0, 8)
        self.body.setSpacing(4)
        self.hide()

    def label(self, name):
        label = QLabel(self)
        label.setObjectName(name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.addWidget(label)
        return label


class InlineLog(QPlainTextEdit):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("assistant-inline-log")
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        font = theme.mono_font()
        font.setPixelSize(12)
        self.setFont(font)
        self.document().setDocumentMargin(0)
        self.hide()

    def set_lines(self, lines):
        text = "\n".join(lines)
        if text != self.toPlainText():
            self.setPlainText(text)
            cursor = QTextCursor(self.document())
            cursor.select(QTextCursor.SelectionType.Document)
            block = QTextBlockFormat()
            block.setLineHeight(18, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cursor.mergeBlockFormat(block)
        self.setFixedHeight(min(len(lines) * 18 + 2, 200))
        self.setVisible(bool(lines))


class InlineFields(QFrame):
    """「标签 + 值」两列的一小块明细：标签列固定宽，值列折行也落在值列里。

    为什么不是一个 `QLabel` 里塞 `\n`：`QLabel` 的折行从卡片左边界重新开始，一条
    「最近一步：……」的值一长，第二行就和标签列并排——屏幕上看像又一个字段名。
    两列之后值有自己稳定的左边界，行与行之间标签也收在同一道沟槽里。
    """

    def __init__(self, parent=None, *, object_name: str = "") -> None:
        super().__init__(parent)
        self._name = object_name
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(0)
        self._grid.setVerticalSpacing(2)
        self._grid.setColumnMinimumWidth(0, INLINE_FIELD_LABEL_WIDTH)
        self._grid.setColumnStretch(1, 1)
        self._rows: list = []          # [(标签, 值)]：`text()` 与重画共用同一份事实
        self._widgets: list = []       # [(标签控件, 值控件)]：按行复用，不逐帧重建
        self.hide()

    def set_fields(self, fields) -> None:
        """换一批「标签, 值」（空标签 = 那一句本身就是一句话，不占标签列）。"""
        self._rows = [(str(label or ""), str(value or ""))
                      for label, value in (fields or ())]
        while len(self._widgets) < len(self._rows):
            self._widgets.append(self._new_row(len(self._widgets)))
        for index, (label_widget, value_widget) in enumerate(self._widgets):
            if index >= len(self._rows):
                label_widget.hide()
                value_widget.hide()
                continue
            label, value = self._rows[index]
            label_widget.setText(f"{label}：" if label else "")
            label_widget.setVisible(bool(label))
            value_widget.setText(value)
            value_widget.show()
        self.setVisible(bool(self._rows))

    def _new_row(self, index):
        label_widget = QLabel(self)
        label_widget.setObjectName(self._name)
        label_widget.setTextFormat(Qt.TextFormat.PlainText)
        # 标签右对齐（贴在值左边那道沟槽上）。对齐是标签**自己**的文字对齐，不是布局
        # 对齐参数——给 `addWidget` 传对齐位会让那一格按 sizeHint 定死，值列就拿不到
        # 剩下的宽度，长值也就不折行了。
        label_widget.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self._grid.addWidget(label_widget, index, 0)
        value_widget = QLabel(self)
        value_widget.setObjectName(self._name)
        value_widget.setTextFormat(Qt.TextFormat.PlainText)
        value_widget.setWordWrap(True)
        value_widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._grid.addWidget(value_widget, index, 1)
        return label_widget, value_widget

    def text(self) -> str:
        """这一块的纯文本（`标签：值` 一行一条）：读屏、悬停与既有读者都读这一份。"""
        return "\n".join(f"{label}：{value}" if label else value
                         for label, value in self._rows if value)

    def rows(self) -> tuple:
        """`[(标签控件, 值控件)]`：量两列对齐的读法（守卫用它量值列的左边界）。"""
        return tuple(self._widgets)


def inline_margins(parent):
    left = (theme.AVATAR_MESSAGE + theme.MESSAGE_AVATAR_GAP
            if parent is not None and parent.objectName() == "assistant-conversation-body" else 0)
    return left, 0, 0, 0


def inline_status(parent):
    label = QLabel(parent)
    label.setFixedWidth(16)
    font = theme.mono_font()
    font.setPixelSize(12)
    label.setFont(font)
    label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    return label


def set_inline_status(label, symbol):
    label.setText(symbol)
    label.setStyleSheet(f"color: {STATUS_COLORS[symbol]};")


def inline_action(text, name, parent, *, destructive=False):
    button = QPushButton(text, parent)
    button.setObjectName(name)
    button.setProperty("destructive", destructive)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setAutoDefault(False)
    button.setFixedHeight(ROW_HEIGHT)
    return button


class InlineConfirm(QObject):
    def __init__(self, button, confirmed):
        super().__init__(button)
        self.button = button
        self.confirmed = confirmed
        self.original = button.text()
        self.deadline = 0.0
        button.clicked.connect(self.click)
        button.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Leave, QEvent.Type.FocusOut, QEvent.Type.Hide):
            self.reset()
        elif event.type() in (QEvent.Type.Enter, QEvent.Type.MouseMove, QEvent.Type.KeyPress):
            if self.deadline and time.monotonic() >= self.deadline:
                self.reset()
        return False

    def reset(self):
        if self.deadline:
            self.deadline = 0.0
            self.button.setText(self.original)

    def click(self):
        now = time.monotonic()
        if now < self.deadline:
            self.reset()
            self.confirmed()
        else:
            self.deadline = now + 3
            self.button.setText(f"确认{self.original}")


def _duration(ms: int) -> str:
    seconds = (max(0, ms) + 500) // 1000
    if not seconds:
        return ""
    if seconds < 90:
        return f"{seconds} 秒"
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    return " ".join(f"{value} {unit}" for value, unit in (
        (hours, "小时"), (mins, "分"), (secs, "秒")) if value)


def service_command(service) -> str:
    """后台服务那一行显示的命令（换行压成一行，屏上只出现一次）。"""
    args = tuple(getattr(service, "args", ()) or ())
    return " ".join(" ".join((getattr(service, "program", "") or "未知命令", *args)).splitlines())


def service_state_text(service) -> str:
    """行右侧那一格的状态词；异常退出与正常退出分开说。"""
    if service.state == "exited" and service.exit_code not in (None, 0):
        return "异常退出"
    return STATE_TEXT.get(service.state, "状态未知")


def service_glyph_state(service) -> str:
    """后台服务的图形状态：行与标题/计数共用同一份判据。"""
    if service.is_running:
        return STATE_RUNNING
    if service.state == "exited":
        return STATE_DONE if service.exit_code in (None, 0) else STATE_FAILED
    return STATE_STOPPED


class BackgroundServiceRow(QFrame):
    """动作只影响这一个服务，不动回合。"""

    retainRequested = Signal(str, int)
    stopRequested = Signal(str, int)

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(ROW_OBJECT)
        self._service = service
        self._expanded = False
        self._note = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.ACTIVITY_GAP)
        head = QHBoxLayout()
        head.setSpacing(12)
        layout.addLayout(head)
        self._head = head

        self.expand_button = InlineDisclosure(self)
        self.expand_button.clicked.connect(self.toggle)
        head.addWidget(self.expand_button, 1)
        summary = QHBoxLayout(self.expand_button)
        summary.setContentsMargins(0, 0, InlineDisclosure.CARET_SLOT, 0)
        summary.setSpacing(8)
        self.status_glyph = StatusGlyph(STATE_PENDING, self.expand_button)
        summary.addWidget(self.status_glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        self.text_label = InlineText(self.expand_button)
        self.text_label.setObjectName("assistant-background-text")
        command_font = theme.mono_font()
        command_font.setPixelSize(13)
        self.text_label.setFont(command_font)
        summary.addWidget(self.text_label, 1)
        # 右侧对齐：状态词 + 跑了多久。它们都是元信息（12），不抢命令那一行的注意力。
        self.state_label = QLabel(self.expand_button)
        self.state_label.setObjectName("assistant-background-state")
        self.state_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        summary.addWidget(self.state_label)
        self.lifetime_label = QLabel(self.expand_button)
        self.lifetime_label.setObjectName("assistant-inline-meta")
        self.lifetime_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        summary.addWidget(self.lifetime_label)

        self.retain_button = inline_action(RETAIN_TEXT, ROW_BUTTON_OBJECT, self)
        self.retain_button.clicked.connect(self.request_retain)
        self.stop_button = inline_action(STOP_TEXT, ROW_BUTTON_OBJECT, self, destructive=True)
        self.stop_button.setToolTip("只停这一个后台服务，不动这一轮；请在 3 秒内再次点击确认")
        self._stop_confirm = InlineConfirm(self.stop_button, self.request_stop)
        head.addWidget(self.stop_button)

        # 展开的明细是一层**次级软底**表面（日志 + pid 事实 + 保留运行）。
        # 左内距多让出「图形 + 间隙」：明细文字对齐到命令那一列，而不是比它更左。
        self._detail = ActivitySection(self)
        self._detail.body.setContentsMargins(
            theme.ACTIVITY_SECTION_PAD + StatusGlyph.SIZE + ROW_GLYPH_GAP,
            theme.ACTIVITY_SECTION_PAD, theme.ACTIVITY_SECTION_PAD,
            theme.ACTIVITY_SECTION_PAD)
        layout.addWidget(self._detail)
        self.note_label = QLabel(self._detail)
        self.note_label.setObjectName("assistant-background-note")
        self.note_label.setTextFormat(Qt.TextFormat.PlainText)
        self.note_label.setWordWrap(True)
        self._detail.body.addWidget(self.note_label)
        self.note_label.hide()
        self.log = InlineLog(self._detail)
        self.log.setAccessibleName("后台服务日志")
        self._detail.body.addWidget(self.log)
        self.detail_label = QLabel(self._detail)
        self.detail_label.setObjectName("assistant-inline-meta")
        self.detail_label.setWordWrap(False)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self._footer_row = QHBoxLayout()
        self._footer_row.setContentsMargins(0, 0, 0, 0)
        self._footer_row.setSpacing(8)
        self._footer_row.addWidget(self.detail_label, 1)
        self._footer_row.addWidget(self.retain_button, 0, Qt.AlignmentFlag.AlignRight)
        self._detail.body.addLayout(self._footer_row)
        self._render()

    def service(self):
        return self._service

    def task_id(self) -> str:
        return str(self._service.task_id or "")

    def is_expanded(self) -> bool:
        return self._expanded

    def caret_direction(self) -> str:
        """这一行行尾的折叠标记方向（"right" / "down"）。"""
        return self.expand_button.caret_direction()

    def detail_text(self) -> str:
        return "\n".join(filter(None, (self.log.toPlainText(), self.detail_label.text())))

    def note_text(self) -> str:
        return self._note

    def bind_service(self, service) -> None:
        if (service.state, service.revision) != (self._service.state, self._service.revision):
            self._stop_confirm.reset()
        self._service = service
        self._render()

    def set_note(self, text: str, *, failed: bool = False) -> None:
        self._note = str(text or "")[:ACTION_NOTE_MAX]
        self.note_label.setText(self._note)
        self.note_label.setVisible(bool(self._note))
        self.note_label.setProperty("failed", bool(failed))
        if self._note and not self._expanded:
            self.toggle()

    def request_retain(self) -> None:
        service = self._service
        if service.owner_scope == "turn" and service.is_running:
            self.retainRequested.emit(str(service.task_id), int(service.revision))

    def request_stop(self) -> None:
        service = self._service
        if service.is_running:
            self.stopRequested.emit(str(service.task_id), int(service.revision))

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self._detail.setVisible(self._expanded)
        self._render()

    def _render(self) -> None:
        service = self._service
        running = service.is_running
        state = service_state_text(service)
        self.status_glyph.set_state(self.state())
        command = service_command(service)
        # 命令在屏上只出现**一次**（标题行不再套一层 `运行(...)` 的调试括号）。
        self.text_label.setText(command)
        self.text_label.setToolTip(command)
        self.state_label.setText(state)
        self.state_label.setVisible(bool(state))
        age = _duration(service.age_ms)
        self.lifetime_label.setText(age if running and age else "")
        self.lifetime_label.setVisible(bool(self.lifetime_label.text()))
        self.stop_button.setVisible(running)
        self.stop_button.setToolTip(
            f"只停这一个后台服务「{command}」：不动这一轮；请在 3 秒内再次点击确认")
        self.stop_button.setAccessibleName(f"停止后台服务：{command}")
        self._sync_action_column()
        self.retain_button.setVisible(service.owner_scope == "turn" and running)
        retained = "已保留，回合结束也不会停它"
        self.retain_button.setToolTip("模型请求保留，只有你能决定"
                                      if service.keep_alive_requested else "回合结束后继续运行")
        action = "收起" if self._expanded else "查看"
        extra = [f"跑了 {age}"] if not running and age else []
        if service.owner_scope == "session":
            extra.append(retained)
        if service.exit_code is not None:
            extra.append(f"退出码 {service.exit_code}")
        reason = ""
        if service.stop_reason:
            reason = _STOP_REASONS.get(service.stop_reason, "停止原因未知")
            extra.append(reason)
        self.expand_button.setAccessibleName(f"{action}后台服务详情：{state}，{command}")
        self.expand_button.setAccessibleDescription("；".join(extra))
        if service.stop_reason:
            extra.append(f"停止原因：{service.stop_reason}")
        self.expand_button.setToolTip("\n".join((f"{action}后台服务详情 · {state}", command, *extra)))
        self.expand_button.set_caret_direction("down" if self._expanded else "right")
        if self._expanded:
            self._render_detail(reason)

    def showEvent(self, event):  # noqa: N802 - Qt API
        super().showEvent(event)
        self._sync_action_column()

    def changeEvent(self, event):  # noqa: N802 - Qt API
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._sync_action_column()

    def _sync_action_column(self) -> None:
        """没有行动按钮的行保留同样宽的行动列：折叠标记与状态词因此对齐在同一条竖线。"""
        visible = [] if self.stop_button.isHidden() else [self.stop_button]
        spacing = self._head.spacing()
        reserve = self.stop_button.sizeHint().width()
        if not visible:
            margin = reserve + spacing
        else:
            used = sum(button.sizeHint().width() for button in visible) + spacing * len(visible)
            margin = max(0, reserve + spacing - used)
        self._head.setContentsMargins(0, 0, margin, 0)

    def state(self) -> str:
        """这一行**画出来**的图形状态（与 `StateText` 同一个判据）。"""
        return service_glyph_state(self._service)

    def state_text(self) -> str:
        return self.state_label.text()

    def glyph_state(self) -> str:
        """屏上那颗图形**实际**画成的状态（与 `state()` 同一个判据）。"""
        return self.status_glyph.state()

    def _render_detail(self, reason: str) -> None:
        service = self._service
        self._render_log()
        footer = f"pid {service.pid}" if service.pid else ""
        if footer and service.active_processes is not None:
            footer += f" · 还有 {service.active_processes} 个子进程"
        if reason or service.exit_code not in (0, None):
            code = f"退出码 {service.exit_code}" if service.exit_code is not None else ""
            result = " · ".join(filter(None, (reason, code)))
            footer = "\n".join(filter(None, (result, footer)))
        self.detail_label.setText(footer)
        self.detail_label.setVisible(bool(footer))

    def _render_log(self) -> None:
        service = self._service
        lines = []
        errors = []
        for name, stream in (("标准输出", service.stdout), ("错误输出", service.stderr)):
            lines.extend((stream.text or "").rstrip("\n").splitlines())
            if stream.omitted_bytes:
                lines.append(f"日志不全：已显示 {stream.kept_bytes} 字节，"
                             f"另有 {stream.omitted_bytes} 字节未保留")
            if stream.missing_chunks:
                lines.append(f"日志缺 {stream.missing_chunks} 块：这一段读不全，不当作完整日志")
            if stream.blob_error:
                lines.append(f"{name}的日志未能保存")
                errors.append(f"{name}：{stream.blob_error}")
        self.log.set_lines(lines)
        self.log.setToolTip("\n".join(errors))


class BackgroundServicesPanel(QFrame):
    """活动坞（`background` 槽）里的**后台服务**：标题行 + 每个服务一行。

    标题行给出真实数量与在跑/失败/已停计数（`1 个 · 1 个在跑`），折叠时中间保留当前
    服务的命令与状态；每个服务一行，没有服务时整块收起。标题行可点，用来收起/展开所有
    行（默认展开：用户起的服务不该藏着）。
    """

    retainRequested = Signal(str, int)
    stopRequested = Signal(str, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName(PANEL_OBJECT)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._services: tuple = ()
        self._widgets: list = []
        self._expanded = True
        self._rows_layout = QVBoxLayout(self)
        self._rows_layout.setContentsMargins(*inline_margins(parent))
        self._rows_layout.setSpacing(theme.ACTIVITY_GAP)
        self.header = ActivityHeader(HEADER_TITLE, self)
        self.header.clicked.connect(self._toggle_rows)
        self._rows_layout.addWidget(self.header)

    def services(self) -> tuple:
        return self._services

    def row_widgets(self) -> tuple:
        return tuple(self._widgets)

    def header_title(self) -> str:
        return self.header.title_text()

    def header_meta(self) -> str:
        return self.header.meta_text()

    def caret_direction(self) -> str:
        return self.header.caret_direction()

    def is_expanded(self) -> bool:
        return bool(self._expanded)

    def _toggle_rows(self) -> None:
        self._expanded = not self._expanded
        for widget in self._widgets:
            widget.setVisible(self._expanded)
        self._render_header()

    def status_counts(self) -> dict[str, int]:
        """后台服务的真实计数（全部服务都算：在跑 / 失败 / 已停 / 正常退出）。"""
        counts = {"total": len(self._services), "running": 0, "failed": 0,
                  "stopped": 0, "done": 0}
        keys = {STATE_RUNNING: "running", STATE_FAILED: "failed",
                STATE_STOPPED: "stopped", STATE_DONE: "done"}
        for service in self._services:
            key = keys.get(service_glyph_state(service))
            if key:
                counts[key] += 1
        return counts

    def meta_from_rows(self) -> str:
        """标题行右侧的真实数量：在跑 / 失败 / 已停分别计数，不把失败混成"都已结束"。"""
        counts = self.status_counts()
        total = counts["total"]
        if not total:
            return "0 个"
        parts = [f"{total} 个"]
        if counts["failed"]:
            parts.append(f"{counts['failed']} 个失败")
        if counts["running"]:
            parts.append(f"{counts['running']} 个在跑")
        if counts["stopped"]:
            parts.append(f"{counts['stopped']} 个已停")
        if counts["done"] and (counts["failed"] or counts["running"] or counts["stopped"]):
            parts.append(f"{counts['done']} 个已退出")
        if not (counts["failed"] or counts["running"] or counts["stopped"]):
            parts.append("都已结束")
        return " · ".join(parts)

    def header_state(self) -> str:
        counts = self.status_counts()
        if counts["running"]:
            return STATE_RUNNING
        if counts["failed"]:
            return STATE_FAILED
        if self._services and counts["done"] == counts["total"]:
            return STATE_DONE
        return STATE_STOPPED

    def current_service(self):
        """折叠时保留的那一个对象：先看在跑的，再看失败的，最后第一条。"""
        services = self._services
        if not services:
            return None
        for service in services:
            if service.is_running:
                return service
        for service in services:
            if service_glyph_state(service) == STATE_FAILED:
                return service
        return services[0]

    def current_text(self) -> str:
        """折叠时标题行中间保留的对象与当前动作（命令 · 状态）。"""
        service = self.current_service()
        if service is None:
            return ""
        return f"{service_command(service)} · {service_state_text(service)}"

    def _render_header(self) -> None:
        self.header.set_glyph(self.header_state())
        self.header.set_meta(self.meta_from_rows())
        self.header.set_current("" if self._expanded else self.current_text())
        self.header.set_expanded(self._expanded)
        current = "" if self._expanded else self.current_text()
        self.header.setAccessibleName(" ".join(
            filter(None, (HEADER_TITLE, self.meta_from_rows(), current))))
        self.header.setAccessibleDescription(current)
        tip = "收起后台服务" if self._expanded else "展开后台服务"
        self.header.setToolTip("\n".join(filter(None, (tip, current))))

    def show_services(self, services, *, quiescent: bool | None = None) -> None:
        """把一批服务画上去（幂等：同一批再喂一遍不重建控件）。"""
        services = tuple(services or ())
        self._services = services
        reusable = {widget.task_id(): widget for widget in self._widgets}
        widgets = []
        for service in services:
            widget = reusable.pop(str(service.task_id or ""), None)
            if widget is None:
                widget = BackgroundServiceRow(service, self)
                widget.retainRequested.connect(self.retainRequested)
                widget.stopRequested.connect(self.stopRequested)
            else:
                widget.bind_service(service)
            widgets.append(widget)
        for stale in reusable.values():
            self._rows_layout.removeWidget(stale)
            stale.setParent(None)
            stale.deleteLater()
        self._widgets = widgets
        self._render_header()
        self._relayout(widgets)
        self.setVisible(bool(services))

    def set_row_note(self, task_id: str, text: str, *, failed: bool = False) -> None:
        for widget in self._widgets:
            if widget.task_id() == str(task_id or ""):
                widget.set_note(text, failed=failed)
                return

    def _relayout(self, widgets) -> None:
        current = [self._rows_layout.itemAt(index).widget()
                   for index in range(self._rows_layout.count())]
        if current == [self.header, *widgets]:
            return
        for widget in widgets:
            self._rows_layout.removeWidget(widget)
        for index, widget in enumerate(widgets, start=1):
            self._rows_layout.insertWidget(index, widget)
            widget.setVisible(self._expanded)


def _prefetch_rpc_modules() -> None:
    """调用线程（GUI）：把后台 RPC 的调用面先取进 `sys.modules`，worker 只读缓存。

    为什么必须在这里：`run_action` 是这块界面唯一的线程闸门，而 worker 只拿到调用方给的
    `callable_`（`background.list/retain/stop` 都落在 `pet.harness_client.client`）。如果
    那个 callable 的**第一次**调用才把客户端模块载进来，那次 import 就落在后台线程上——
    与 `heavy_imports.py` 模块 docstring 记的那族崩溃同源（`marshal` 一个 `.pyc` 与进程里
    另一根线程的 GC 撞车，`0xC0000005`；崩时线程已经持 import 锁，加锁修不了）。

    预取是旁路：失败只记，真要用时该抛的还会抛（与预热模块同一条纪律）。
    """
    try:
        importlib.import_module("pet.harness_client.client")
    except Exception:  # noqa: BLE001 - 预取失败不许影响这次调用
        log.warning("后台动作没能预取 RPC 客户端模块（真调用时会自己 import）", exc_info=True)


def run_action(callable_, on_result) -> None:
    """在工作线程里跑一次动作，把 `(结果, 错误)` 交回给队列连接的回调。

    为什么不在 GUI 线程直接调：`background.retain/stop` 是 RPC，最长 20 秒；同步调等于
    用户点一下界面就不响应。回调必须是**模块级函数 + 纯数据**（`functools.partial`），
    落到 GUI 线程的信号上——`BackgroundBridge` 用的是 `offthread.ResultPort` 的 `posted`
    （跨线程自动排队）；把控件/跳板的绑定方法交给线程就是把它交回非 GUI 线程析构。

    import 的位置也是这条契约的一部分：RPC 模块由 :func:`_prefetch_rpc_modules` 在调用
    线程先取好，worker 里只有一次字典命中（见那个函数的 docstring）。
    """
    _prefetch_rpc_modules()

    def work() -> None:
        result = None
        error = ""
        try:
            result = callable_()
        except Exception as failure:  # noqa: BLE001 - 失败原因必须回显，不许静默
            error = str(failure) or type(failure).__name__
        on_result(result, error)

    threading.Thread(target=work, name="assistant-background-action", daemon=True).start()


def _post_outcome(post, kind: str, action: str, task_id: str, result, error) -> bool:
    """工作线程：把一次 `background.*` 的结局投回 GUI 线程（模块级函数 + 纯数据）。"""
    what = f"后台服务结局（{'停止/保留' if kind == KIND_ACTION else '列表'} / {task_id or '—'}）"
    return offthread.deliver(post, (kind, action, task_id, result, error), what=what)


class BackgroundBridge(QObject):
    """把 `background.*` 的三类异步结果送回 GUI 线程的唯一钉子。

    * `refreshed(list|None, error)` —— 一次列表读取的结局；
    * `acted(action, taskId, control|None, error)` —— 保留/停止的结局。

    三个 RPC 都在工作线程里跑；没有它就得在 GUI 线程同步等 20 秒。

    结局落点是 `offthread.ResultPort`：工作线程只拿 `port()` 那枚记号句柄（**不持有**
    本对象），所以"面板先死、worker 后收口"时释放本对象的仍是 GUI 线程。

    必须有 **GUI 侧父宿主**（`HarnessLane._background_hop` 传 `QApplication`）：本对象与它的
    `_hop`（`ResultPort`）互相连接成环，Python 侧收不干净；无父时 C++ 析构只能等 GC，
    而 GC 落在哪根线程，`~QObject` 就在哪根线程上（`pet/qt_delivery.py` 的开头）。关窗时
    由 lane `deleteLater()` 收回，所以它不会陪应用活到进程结束。
    """

    refreshed = Signal(object, str)
    acted = Signal(str, str, object, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._hop = offthread.ResultPort(self)
        self._hop.posted.connect(self._on_posted)

    def request_refresh(self, callable_) -> None:
        run_action(callable_, partial(_post_outcome, self._hop.port(), KIND_REFRESH, "", ""))

    def request_action(self, action: str, task_id: str, callable_) -> None:
        run_action(callable_,
                   partial(_post_outcome, self._hop.port(), KIND_ACTION, action, task_id))

    def _on_posted(self, payload) -> None:
        """GUI 线程：工作线程那次 RPC 的结局到了（载荷只有纯数据）。"""
        try:
            kind, action, task_id, result, error = payload
        except (TypeError, ValueError):
            return
        if kind == KIND_ACTION:
            self.acted.emit(action, task_id, result, error)
        else:
            self.refreshed.emit(result, error)
