# -*- coding: utf-8 -*-
from __future__ import annotations

import re

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QGuiApplication, QTextBlockFormat, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .theme import C, font
from ...chat.markdown_view import markdown_to_html

_FENCE_RE = re.compile(r"^```([^\n`]*)\n(.*?)^```[ \t]*$", re.M | re.S)


def render_markdown_html(text: str, *, line_height_pct: int = 160) -> str:
    html = markdown_to_html(str(text or ""), link_color=C["accent"])
    html = re.sub(r"line-height:\d+%", f"line-height:{line_height_pct}%", html)
    html = html.replace(
        "font-family:'Consolas','Courier New',monospace",
        "font-family:'Cascadia Mono','Consolas',monospace",
    )
    html = html.replace("background-color:rgba(127,127,127,0.16)", "background-color:rgba(49,95,159,0.08)")
    html = html.replace('cellpadding="4"', 'cellpadding="6"')
    html = html.replace("<td>", '<td style="border: 1px solid #E8E3DA;">')
    html = html.replace("<th>", '<th style="border: 1px solid #E8E3DA; background-color: #F3F0EA;">')
    return html


def apply_proportional_line_height(doc, percent: int) -> None:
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
        self.setAccessibleName("助手富文本回答")
        doc = self.document()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(font(15, QFont.Weight.Normal))
        self.document().documentLayout().documentSizeChanged.connect(self._sync_height)
        if markdown_text:
            self.set_markdown(markdown_text)

    def set_markdown(self, text: str):
        self.setHtml(render_markdown_html(str(text), line_height_pct=160))
        doc = self.document()
        doc.setDefaultFont(font(15, QFont.Weight.Normal))
        apply_proportional_line_height(doc, 136)
        self._sync_height()

    def _sync_height(self, *args):
        h = max(26, int(self.document().size().height()) + 4)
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
        self.language_label.setFont(font(11, QFont.Weight.Medium, mono=True))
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
        self.editor.setFont(font(12, QFont.Weight.Normal, mono=True))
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
                self._add_prose(lay, before)
            card = CodeBlockCard(match.group(1), match.group(2), self)
            self._code_blocks.append(card)
            lay.addWidget(card)
            pos = match.end()
        tail = text[pos:].strip()
        if tail:
            self._add_prose(lay, tail)
        if not self._prose_views and not self._code_blocks:
            self._add_prose(lay, text)

    def _add_prose(self, lay: QVBoxLayout, chunk: str):
        pv = MarkdownTextView(chunk, self)
        self._prose_views.append(pv)
        lay.addWidget(pv)

    def prose_views(self) -> list[MarkdownTextView]:
        return list(self._prose_views)

    def code_blocks(self) -> list[CodeBlockCard]:
        return list(self._code_blocks)
