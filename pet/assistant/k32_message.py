# -*- coding: utf-8 -*-
"""K3.2 消息流与富文本纯视图件（只渲染传入投影字段，不生成任何演示内容）。"""

from __future__ import annotations

import re

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import (
    QFont,
    QGuiApplication,
    QTextBlockFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..chat.markdown_view import markdown_to_html
from . import k32_theme
from .k32_chrome import ClickFrame, ElidedLabel, clear_layout, icon, whale_pixmap
from .status_glyph import (
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_STOPPED,
    StatusGlyph,
)

C = k32_theme.K32_TOKENS
_FENCE_RE = re.compile(r"^```([^\n`]*)\n(.*?)^```[ \t]*$", re.M | re.S)
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Cascadia Mono"


def _font(px: int, weight: int = 400, mono: bool = False) -> QFont:
    f = QFont(FONT_MONO if mono else FONT_UI)
    f.setPixelSize(px)
    f.setWeight(QFont.Weight(weight))
    return f


def render_markdown_html(text: str, *, link_color: str | None = None) -> str:
    html = markdown_to_html(str(text or ""), link_color=link_color or C["K32_ACCENT"])
    html = html.replace(
        "font-family:'Consolas','Courier New',monospace",
        "font-family:'Cascadia Mono','Consolas',monospace",
    )
    html = html.replace("background-color:rgba(127,127,127,0.16)", "background-color:rgba(63,98,216,0.08)")
    html = html.replace('cellpadding="4"', 'cellpadding="6"')
    html = html.replace("<td>", f'<td style="border: 1px solid {C["K32_LINE"]};">')
    html = html.replace("<th>", f'<th style="border: 1px solid {C["K32_LINE"]}; background-color: {C["K32_CARD_HEAD"]};">')
    return html


def apply_proportional_line_height(doc, percent: int) -> None:
    """严格在块内部选区设置行高（不跨段尾换行，避免把标题并入列表）。"""
    it = doc.begin()
    max_pos = max(0, doc.characterCount() - 1)
    while it.isValid():
        start = it.position()
        length = it.length()
        bf = QTextBlockFormat(it.blockFormat())
        bf.setLineHeight(float(percent), 1)
        cur = QTextCursor(doc)
        if length > 3:
            s_pos = min(start + 1, max_pos)
            e_pos = min(start + length - 2, max_pos)
            if e_pos > s_pos:
                cur.setPosition(s_pos)
                cur.setPosition(e_pos, QTextCursor.MoveMode.KeepAnchor)
            else:
                cur.setPosition(s_pos)
        else:
            cur.setPosition(min(start, max_pos))
        cur.setBlockFormat(bf)
        it = it.next()


class MarkdownTextView(QTextBrowser):
    def __init__(self, markdown_text: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("markdownTextView")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setReadOnly(True)
        self.setOpenExternalLinks(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("助手回答正文")
        self._last_md: str | None = None
        doc = self.document()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(_font(15))
        self.document().documentLayout().documentSizeChanged.connect(self._sync_height)
        if markdown_text:
            self.set_markdown(markdown_text)

    def set_markdown(self, text: str, *, force: bool = False):
        text = str(text or "")
        if not force and text == self._last_md:
            self._sync_height()
            return
        self._last_md = text
        self.setHtml(render_markdown_html(text))
        doc = self.document()
        doc.setDefaultFont(_font(15))
        apply_proportional_line_height(doc, 136)
        self._sync_height()

    def _sync_height(self, *args):
        h = max(24, int(self.document().size().height()) + 4)
        if self.height() != h:
            self.setFixedHeight(h)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()


class CodeBlockCard(QFrame):
    def __init__(self, language: str, code: str, parent=None):
        super().__init__(parent)
        self.setObjectName("codeBlockCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.code_text = code.rstrip("\n")
        self.language = (language or "code").strip() or "code"

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QWidget(self)
        head.setObjectName("codeBlockHead")
        h = QHBoxLayout(head)
        h.setContentsMargins(12, 5, 8, 4)
        h.setSpacing(8)
        self.language_label = QLabel(self.language, head)
        self.language_label.setObjectName("codeBlockLang")
        self.language_label.setFont(_font(11, 500, mono=True))
        h.addWidget(self.language_label)
        h.addStretch(1)
        self.copy_btn = QPushButton("复制代码", head)
        self.copy_btn.setObjectName("ghostAction")
        self.copy_btn.setAutoDefault(False)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setFixedHeight(24)
        self.copy_btn.clicked.connect(self.copy_code)
        h.addWidget(self.copy_btn)
        lay.addWidget(head)

        self.editor = QTextEdit(self)
        self.editor.setObjectName("codeBlockEditor")
        self.editor.setReadOnly(True)
        self.editor.setAcceptRichText(False)
        self.editor.setFont(_font(12, 400, mono=True))
        self.editor.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.editor.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.editor.setFrameShape(QFrame.Shape.NoFrame)
        self.editor.document().setDocumentMargin(10)
        self.editor.setPlainText(self.code_text)
        self.editor.document().documentLayout().documentSizeChanged.connect(self._sync_height)
        lay.addWidget(self.editor)

        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(1400)
        self._copy_timer.timeout.connect(lambda: self.copy_btn.setText("复制代码"))
        self._sync_height()

    def _sync_height(self, *args):
        doc_h = int(self.editor.document().size().height())
        h = max(38, min(280, doc_h + 8))
        if self.editor.height() != h:
            self.editor.setFixedHeight(h)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()

    def copy_code(self):
        QGuiApplication.clipboard().setText(self.code_text)
        self.copy_btn.setText("已复制")
        self._copy_timer.start()


class MarkdownReply(QWidget):
    def __init__(self, markdown_text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("markdownReply")
        self.setMaximumWidth(800)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._prose_views: list[MarkdownTextView] = []
        self._code_blocks: list[CodeBlockCard] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        text = str(markdown_text or "")
        pos = 0
        for match in _FENCE_RE.finditer(text):
            before = text[pos:match.start()].strip()
            if before:
                pv = MarkdownTextView(before, self)
                self._prose_views.append(pv)
                lay.addWidget(pv)
            card = CodeBlockCard(match.group(1), match.group(2), self)
            self._code_blocks.append(card)
            lay.addWidget(card)
            pos = match.end()
        tail = text[pos:].strip()
        if tail:
            pv = MarkdownTextView(tail, self)
            self._prose_views.append(pv)
            lay.addWidget(pv)
        if not self._prose_views and not self._code_blocks:
            pv = MarkdownTextView(text, self)
            self._prose_views.append(pv)
            lay.addWidget(pv)

    def prose_views(self):
        return list(self._prose_views)

    def code_blocks(self):
        return list(self._code_blocks)


def tool_visual_state(row) -> str:
    outcome = str(getattr(row, "outcome", "") or "")
    if outcome == "succeeded":
        return STATE_DONE
    if outcome == "failed":
        return STATE_FAILED
    if outcome in ("not_started", "outcome_unknown", "cancelled_quiescent"):
        return STATE_STOPPED
    state = str(getattr(row, "state", "") or "")
    if state in ("intent", "authorized", "started"):
        return STATE_RUNNING
    return STATE_PENDING


def tool_meta_text(row) -> str:
    parts = []
    outcome_txt = str(getattr(row, "result_text", "") or "") or str(getattr(row, "outcome", "") or "")
    if outcome_txt:
        parts.append(outcome_txt)
    code = getattr(row, "exit_code", None)
    if code is not None:
        parts.append(f"exit {code}")
    if bool(getattr(row, "truncated", False)):
        parts.append("输出截断")
    return " · ".join(parts)


class ToolTraceRow(QWidget):
    readOutputRequested = Signal(str, object)

    def __init__(self, tool_row, expanded: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("toolRow")
        self.operation_id = str(getattr(tool_row, "operation_id", "") or "")
        self._tool_row = tool_row
        self._expanded = bool(expanded)
        self._out_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.head = ClickFrame(self)
        self.head.setObjectName("toolHeader")
        self.head.setFixedHeight(32)
        h = QHBoxLayout(self.head)
        h.setContentsMargins(5, 0, 6, 0)
        h.setSpacing(8)
        self.glyph = StatusGlyph(tool_visual_state(tool_row), self.head)
        h.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        label = str(getattr(tool_row, "label", "") or getattr(tool_row, "tool_name", "") or "工具")
        self.title_lab = ElidedLabel(label, "toolTitle")
        self.title_lab.setMaximumWidth(240)
        h.addWidget(self.title_lab, 0)
        self.target_lab = ElidedLabel(str(getattr(tool_row, "target", "") or ""), "mutedText")
        h.addWidget(self.target_lab, 1)
        self.meta_lab = QLabel(tool_meta_text(tool_row), self.head)
        self.meta_lab.setObjectName("toolMeta")
        h.addWidget(self.meta_lab, 0)
        self.toggle_btn = QPushButton("展开" if not self._expanded else "收起", self.head)
        self.toggle_btn.setObjectName("ghostAction")
        self.toggle_btn.setAutoDefault(False)
        self.toggle_btn.clicked.connect(self.toggle)
        h.addWidget(self.toggle_btn, 0)
        self.head.clicked.connect(self.toggle)
        lay.addWidget(self.head)

        self.detail = QFrame(self)
        self.detail.setObjectName("toolDetail")
        d = QVBoxLayout(self.detail)
        d.setContentsMargins(10, 8, 10, 8)
        d.setSpacing(6)
        self.summary_lab = QLabel("", self.detail)
        self.summary_lab.setObjectName("monoOut")
        self.summary_lab.setWordWrap(True)
        self.summary_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        d.addWidget(self.summary_lab)
        self.error_lab = QLabel("", self.detail)
        self.error_lab.setWordWrap(True)
        self.error_lab.setObjectName("k32ToolError")
        self.error_lab.hide()
        d.addWidget(self.error_lab)
        self.out_box = QPlainTextEdit(self.detail)
        self.out_box.setObjectName("toolFullOut")
        self.out_box.setReadOnly(True)
        self.out_box.setFixedHeight(180)
        self.out_box.hide()
        d.addWidget(self.out_box)
        self.full_out_btn = QPushButton("读取完整输出", self.detail)
        self.full_out_btn.setObjectName("outlineBtn")
        self.full_out_btn.setAutoDefault(False)
        self.full_out_btn.clicked.connect(self._request_full_output)
        self.full_out_btn.hide()
        d.addWidget(self.full_out_btn, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(self.detail)

        self.update_tool(tool_row)

    def _digest(self) -> str:
        ref = getattr(self._tool_row, "output_ref", None)
        if isinstance(ref, dict):
            return str(ref.get("digest") or ref.get("blob_id") or "")
        return ""

    def update_tool(self, tool_row):
        self._tool_row = tool_row
        self.glyph.set_state(tool_visual_state(tool_row))
        target = str(getattr(tool_row, "target", "") or "")
        self.target_lab.setText(target)
        self.meta_lab.setText(tool_meta_text(tool_row))
        summary = str(getattr(tool_row, "summary", "") or "").strip()
        digest = self._digest()
        self.summary_lab.setText(summary or (f"摘要引用：{digest}" if digest and not self._out_text else target))
        self.summary_lab.setVisible(bool(self.summary_lab.text()))
        err = str(getattr(tool_row, "error_text", "") or "")
        self.error_lab.setText(err)
        self.error_lab.setVisible(bool(err))
        has_full = bool(digest) or bool(self._out_text)
        self.full_out_btn.setVisible(has_full and self._expanded)
        self.full_out_btn.setEnabled(bool(digest or self._out_text))
        self.detail.setVisible(self._expanded)

    def set_full_output(self, text: str, error: str = ""):
        if error:
            self.summary_lab.setText(f"完整输出读取失败：{error}")
            return
        self._out_text = str(text or "")
        self.out_box.setPlainText(self._out_text)
        self.out_box.setVisible(self._expanded and bool(self._out_text))
        self.full_out_btn.setText("重新读取输出")

    def _request_full_output(self):
        if self._out_text:
            self.out_box.setVisible(True)
            return
        digest = self._digest()
        if digest:
            self.full_out_btn.setEnabled(False)
            self.full_out_btn.setText("读取中…")
            self.readOutputRequested.emit(digest, self)

    def toggle(self):
        self.set_expanded(not self._expanded)

    def set_expanded(self, value: bool):
        self._expanded = bool(value)
        self.toggle_btn.setText("收起" if self._expanded else "展开")
        self.detail.setVisible(self._expanded)
        self.full_out_btn.setVisible((bool(self._digest()) or bool(self._out_text)) and self._expanded)
        self.out_box.setVisible(self._expanded and bool(self._out_text))


class TraceGroup(QWidget):
    readOutputRequested = Signal(str, object)

    def __init__(self, rows=(), tools_total: int = 0, parent=None):
        super().__init__(parent)
        self.setObjectName("k32TraceGroup")
        self._expanded_map: dict[str, bool] = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        self.head_row = QHBoxLayout()
        self.head_row.setContentsMargins(0, 2, 0, 2)
        self.group_lab = QLabel("", self)
        self.group_lab.setObjectName("traceGroupLabel")
        self.head_row.addWidget(self.group_lab)
        self.head_row.addStretch(1)
        self.collapse_all_btn = QPushButton("全部收起", self)
        self.collapse_all_btn.setObjectName("ghostAction")
        self.collapse_all_btn.setAutoDefault(False)
        self.collapse_all_btn.clicked.connect(self.toggle_all)
        self.head_row.addWidget(self.collapse_all_btn)
        outer.addLayout(self.head_row)
        self.rows_host = QVBoxLayout()
        self.rows_host.setContentsMargins(0, 0, 0, 0)
        self.rows_host.setSpacing(0)
        outer.addLayout(self.rows_host)
        self.rows: list[ToolTraceRow] = []
        self._tools_total = 0
        self.set_tools(rows, tools_total)

    def set_tools(self, rows, tools_total: int = 0):
        for r in self.rows:
            self._expanded_map[r.operation_id] = r._expanded
        self._tools_total = int(tools_total or 0)
        rows = list(rows or ())
        same_ids = [r.operation_id for r in self.rows] == [str(getattr(r, "operation_id", "")) for r in rows]
        self.group_lab.setText(
            f"执行过程 · 最近 {len(rows)} / 共 {self._tools_total} 步"
            if self._tools_total > len(rows) else f"执行过程 · {len(rows)} 步"
        )
        self.group_lab.setVisible(bool(rows))
        self.collapse_all_btn.setVisible(len(rows) > 1)
        if same_ids and len(self.rows) == len(rows):
            for widget, row in zip(self.rows, rows):
                widget.update_tool(row)
            return
        clear_layout(self.rows_host)
        self.rows = []
        for row in rows:
            opid = str(getattr(row, "operation_id", "") or "")
            expanded = self._expanded_map.get(opid, False)
            w = ToolTraceRow(row, expanded, self)
            w.readOutputRequested.connect(self.readOutputRequested.emit)
            self.rows.append(w)
            self.rows_host.addWidget(w)

    def toggle_all(self):
        any_collapsed = any(not r._expanded for r in self.rows)
        for r in self.rows:
            r.set_expanded(any_collapsed)
        self.collapse_all_btn.setText("全部收起" if any_collapsed else "全部展开")


class UserBubble(QWidget):
    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.text = str(text or "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addStretch(1)
        self.bubble = QFrame(self)
        self.bubble.setObjectName("userBubble")
        bl = QVBoxLayout(self.bubble)
        bl.setContentsMargins(15, 9, 15, 10)
        self.lab = QLabel(self.text, self.bubble)
        self.lab.setObjectName("userText")
        self.lab.setWordWrap(True)
        self.lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bl.addWidget(self.lab)
        lay.addWidget(self.bubble, 0)

    def fit_width(self, column_width: int):
        from PySide6.QtGui import QFontMetrics

        fm = QFontMetrics(self.lab.font())
        lines = self.text.split("\n")
        longest = max((fm.horizontalAdvance(s) for s in lines), default=80)
        max_w = max(260, min(640, int(max(320, column_width) * 0.72)))
        bw = min(max_w, max(120, longest + 34))
        self.bubble.setMaximumWidth(bw)
        self.bubble.setMinimumWidth(min(bw, 120) if longest < bw - 34 else 0)


class TurnView(QWidget):
    retryRequested = Signal(str)
    readOutputRequested = Signal(str, object)

    def __init__(self, prompt: str = "", turn_id: str = "", model_label: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("k32TurnView")
        self.prompt = str(prompt or "")
        self.turn_id = str(turn_id or "")
        self._running = False
        self._last_body = ""
        self._final_reply: MarkdownReply | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(9)
        self.body_lay = lay

        head = QHBoxLayout()
        head.setSpacing(8)
        av = QLabel(self)
        av.setPixmap(whale_pixmap(28, C["K32_ACCENT"]))
        av.setFixedSize(32, 32)
        av.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(av, 0, Qt.AlignmentFlag.AlignTop)
        name = QLabel("肥鱼", self)
        name.setObjectName("assistantName")
        head.addWidget(name, 0, Qt.AlignmentFlag.AlignVCenter)
        self.model_lab = QLabel(str(model_label or ""), self)
        self.model_lab.setObjectName("mutedText")
        head.addWidget(self.model_lab, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_lab = QLabel("", self)
        self.status_lab.setObjectName("mutedText")
        self.status_lab.setWordWrap(True)
        head.addWidget(self.status_lab, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        self.copy_btn = QPushButton("复制", self)
        self.copy_btn.setObjectName("ghostAction")
        self.copy_btn.clicked.connect(self.copy_answer)
        self.retry_btn = QPushButton("重试", self)
        self.retry_btn.setObjectName("ghostAction")
        self.retry_btn.clicked.connect(lambda: self.retryRequested.emit(self.prompt))
        head.addWidget(self.copy_btn)
        head.addWidget(self.retry_btn)
        lay.addLayout(head)

        self.reason_btn = QPushButton("思考过程", self)
        self.reason_btn.setObjectName("ghostAction")
        self.reason_btn.setCheckable(True)
        self.reason_btn.clicked.connect(lambda on: self.reason_box.setVisible(on))
        self.reason_btn.hide()
        lay.addWidget(self.reason_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.reason_box = QLabel("", self)
        self.reason_box.setWordWrap(True)
        self.reason_box.setObjectName("mutedText")
        self.reason_box.hide()
        lay.addWidget(self.reason_box)

        self.stream_view = QTextBrowser(self)
        self.stream_view.setObjectName("k32StreamText")
        self.stream_view.setFrameShape(QFrame.Shape.NoFrame)
        self.stream_view.setReadOnly(True)
        self.stream_view.setOpenExternalLinks(False)
        self.stream_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stream_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stream_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.stream_view.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.stream_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.stream_view.document().setDocumentMargin(0)
        self.stream_view.document().documentLayout().documentSizeChanged.connect(self._sync_stream_h)
        self.stream_view.hide()
        lay.addWidget(self.stream_view)

        self.final_host = QVBoxLayout()
        self.final_host.setContentsMargins(0, 0, 0, 0)
        self.final_host.setSpacing(0)
        lay.addLayout(self.final_host)

        self.tools_group = TraceGroup((), 0, self)
        self.tools_group.readOutputRequested.connect(self.readOutputRequested.emit)
        self.tools_group.hide()
        lay.addWidget(self.tools_group)

        self.terminal_state = ""
        self.set_status("等待开始", running=True)

    def _sync_stream_h(self, *args):
        h = max(24, int(self.stream_view.document().size().height()) + 4)
        if self.stream_view.height() != h:
            self.stream_view.setFixedHeight(h)

    def set_model_label(self, text: str):
        self.model_lab.setText(str(text or ""))

    def set_status(self, text: str, *, running: bool = False, failed: bool = False):
        self._running = bool(running)
        self.status_lab.setText(str(text or ""))
        self.status_lab.setProperty("tone", "failed" if failed else ("running" if running else ""))
        self.status_lab.style().unpolish(self.status_lab)
        self.status_lab.style().polish(self.status_lab)
        self.retry_btn.setVisible(not running and bool(self.prompt))
        self.copy_btn.setVisible(bool(self.plain_text().strip()))

    def set_streaming_body(self, text: str):
        text = str(text or "")
        if text == self._last_body and self.stream_view.isVisible():
            return
        self._last_body = text
        if self._final_reply is not None:
            self._final_reply.hide()
            self._final_reply.deleteLater()
            self._final_reply = None
        self.stream_view.show()
        self.stream_view.setHtml(render_markdown_html(text))
        doc = self.stream_view.document()
        doc.setDefaultFont(_font(15))
        apply_proportional_line_height(doc, 136)
        self._sync_stream_h()

    def set_final_body(self, text: str):
        text = str(text or "")
        if self._final_reply is not None and text == self._last_body:
            return
        self._last_body = text
        self.stream_view.hide()
        if self._final_reply is not None:
            self._final_reply.deleteLater()
            self._final_reply = None
        self._final_reply = MarkdownReply(text, self)
        self.final_host.addWidget(self._final_reply)
        self.copy_btn.setVisible(bool(text.strip()))

    def set_tools(self, rows, tools_total: int = 0):
        rows = list(rows or ())
        self.tools_group.set_tools(rows, tools_total)
        self.tools_group.setVisible(bool(rows))

    def set_reasoning(self, text: str):
        text = str(text or "")
        self.reason_box.setText(text)
        has = bool(text.strip())
        self.reason_btn.setVisible(has)
        self.reason_box.setVisible(has and self.reason_btn.isChecked())

    def plain_text(self) -> str:
        if self._final_reply is not None:
            return "\n\n".join(pv.toPlainText() for pv in self._final_reply.prose_views())
        return self.stream_view.toPlainText()

    def copy_answer(self):
        txt = self.plain_text().strip()
        if txt:
            QGuiApplication.clipboard().setText(txt)
            self.copy_btn.setText("已复制")
            QTimer.singleShot(1400, lambda: self.copy_btn.setText("复制"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_stream_h()


class EmptyState(QWidget):
    suggestionPicked = Signal(str)
    openModelSettingsRequested = Signal()

    STARTERS = (
        ("检查项目并修复失败测试", "先跑聚焦测试定位，再给出最小修改与验证", "检查当前项目的失败测试，定位原因并给出最小修复。"),
        ("并行评审这次改动", "按影响面拆分核查重点，完成后统一核对证据", "评审当前工作区最近的改动，按不同影响面核查风险并给出结论。"),
        ("整理一份验收报告", "汇总改动内容、测试结果和待确认事项", "整理当前改动的验收报告：改动点、测试结果与仍待确认的事项。"),
    )

    def __init__(self, workspace_text: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("k32EmptyState")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 36, 24, 24)
        outer.setSpacing(10)
        outer.addStretch(1)

        top = QHBoxLayout()
        top.setSpacing(16)
        av = QLabel(self)
        av.setPixmap(whale_pixmap(52, C["K32_ACCENT"]))
        av.setFixedSize(64, 64)
        av.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(av, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(4)
        self.ws_lab = ElidedLabel(str(workspace_text or "当前工作区"), "mutedText")
        title = QLabel("从一个目标开始。", self)
        title.setObjectName("emptyTitle")
        sub = QLabel("说明你想达成的结果即可。过程、证据和未确认项都会如实摆出来。", self)
        sub.setObjectName("emptySub")
        sub.setWordWrap(True)
        col.addWidget(self.ws_lab)
        col.addWidget(title)
        col.addWidget(sub)
        top.addLayout(col, 1)
        outer.addLayout(top)

        self.gate_box = QFrame(self)
        self.gate_box.setObjectName("approvalRiskBanner")
        gl = QHBoxLayout(self.gate_box)
        gl.setContentsMargins(12, 9, 12, 9)
        self.gate_lab = QLabel("", self.gate_box)
        self.gate_lab.setWordWrap(True)
        gl.addWidget(self.gate_lab, 1)
        gb = QPushButton("模型与连接设置", self.gate_box)
        gb.setObjectName("outlineBtn")
        gb.clicked.connect(self.openModelSettingsRequested.emit)
        gl.addWidget(gb)
        self.gate_box.hide()
        outer.addWidget(self.gate_box)

        for title_txt, sub_txt, prompt in self.STARTERS:
            row = ClickFrame(self)
            row.setObjectName("starterRow")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 9, 8, 9)
            ic = QLabel(self)
            ic.setPixmap(icon("terminal", C["K32_MUTED"], 16).pixmap(16, 16))
            rl.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
            v = QVBoxLayout()
            v.setSpacing(2)
            t1 = QLabel(title_txt, row)
            t1.setObjectName("starterTitle")
            t2 = QLabel(sub_txt, row)
            t2.setObjectName("starterSub")
            v.addWidget(t1)
            v.addWidget(t2)
            rl.addLayout(v, 1)
            row.clicked.connect(lambda p=prompt: self.suggestionPicked.emit(p))
            outer.addWidget(row)

        kbd = QLabel("按 Enter 发送草稿 · 键入 / 查看全部命令 · Ctrl+K 打开会话库", self)
        kbd.setObjectName("mutedText")
        outer.addWidget(kbd)
        outer.addStretch(2)

    def set_model_gate(self, reason: str):
        reason = str(reason or "").strip()
        self.gate_lab.setText(reason)
        self.gate_box.setVisible(bool(reason))

    def set_workspace_text(self, text: str):
        self.ws_lab.setText(str(text or ""))
