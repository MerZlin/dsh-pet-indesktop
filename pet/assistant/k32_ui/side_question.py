# -*- coding: utf-8 -*-
"""旁路问答（/btw）的只读连续会话投影：单文档增量渲染、锚点保持、可逆收起。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocumentFragment,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QLineEdit,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .theme import C, font
from .markdown_reply import apply_proportional_line_height, render_markdown_html

WIDE_MIN_WIDTH = 1180
SIDE_RAIL_WIDTH = 324
MIN_MESSAGE_AREA = 160
_BOTTOM_TOLERANCE_PX = 8
_PENDING_STATUSES = frozenset({"running", "pending", "waiting", "streaming", "cancelling"})


def clean_side_error(raw: str) -> str:
    import re as _re

    text = str(raw or "").strip()
    if not text or text.lower() == "cancelled":
        return ""
    if "-32601" in text or "method_not_found" in text:
        return "当前引擎版本暂不支持旁路问答接口，请在主对话提问或更新引擎。"
    return _re.sub(r"^\[-?\d+\s+[a-zA-Z_]+\]\s*", "", text).strip()


@dataclass(frozen=True)
class SideQuestionResult:
    sideQuestionId: str = ""
    status: str = ""
    question: str = ""
    answer: str = ""
    error: str = ""
    usage: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)
    sideSessionId: str = ""
    sideBranchId: str = ""
    history: list = field(default_factory=list)

    @classmethod
    def from_value(cls, value) -> "SideQuestionResult":
        if isinstance(value, cls):
            return value
        snake_aliases = {
            "side_question_id": "sideQuestionId",
            "side_session_id": "sideSessionId",
            "side_branch_id": "sideBranchId",
        }
        if isinstance(value, Mapping):
            raw = dict(value)
        else:
            to_map = getattr(value, "to_mapping", None)
            if callable(to_map):
                raw = dict(to_map())
            else:
                raw = {k: getattr(value, k) for k in (
                    "sideQuestionId", "status", "question", "answer", "error",
                    "usage", "cache", "sideSessionId", "sideBranchId", "history",
                ) if hasattr(value, k)}
        for sk, ck in snake_aliases.items():
            if sk in raw and ck not in raw:
                raw[ck] = raw[sk]
        return cls(**{
            name: raw[name] if name in raw else (
                {} if name in {"usage", "cache"} else ([] if name == "history" else "")
            )
            for name in cls.__dataclass_fields__
        })


@dataclass(frozen=True)
class SideTurn:
    question: str = ""
    answer: str = ""
    error: str = ""
    status: str = ""

    @classmethod
    def from_value(cls, value: Mapping) -> "SideTurn":
        return cls(
            question=str(value.get("question") or ""),
            answer=str(value.get("answer") or ""),
            error=str(value.get("error") or ""),
            status=str(value.get("status") or ""),
        )


class SideQuestionPanel(QFrame):
    cancel_requested = Signal()
    closed = Signal()
    ask_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sideQuestionPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("旁路问答，只读")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 11, 12, 11)
        lay.setSpacing(6)

        self._head_layout = QHBoxLayout()
        self._head_layout.setSpacing(6)
        self.title_label = QLabel("旁路问答", self)
        self.title_label.setObjectName("sideQuestionTitle")
        self._head_layout.addWidget(self.title_label)
        self.hint_label = QLabel("只读 · 不影响主任务", self)
        self.hint_label.setObjectName("sideQuestionHint")
        self._head_layout.addWidget(self.hint_label)
        self._head_layout.addStretch(1)

        self.new_content_button = QPushButton("有新回答 ↓", self)
        self.new_content_button.setObjectName("sideNewContentBtn")
        self.new_content_button.setAutoDefault(False)
        self.new_content_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_content_button.setToolTip("跳到旁路最新回答；不会影响主任务或模型执行")
        self.new_content_button.setAccessibleName("跳到旁路最新回答")
        self.new_content_button.clicked.connect(self.jump_to_latest)
        self.new_content_button.hide()
        self.new_content_button.installEventFilter(self)
        self._head_layout.addWidget(self.new_content_button, 0)

        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.setObjectName("outlineBtn")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setAccessibleName("取消旁路问答")
        self.cancel_button.clicked.connect(self.cancel_requested.emit)
        self.cancel_button.hide()
        self._head_layout.addWidget(self.cancel_button, 0)

        self.close_button = QPushButton("收起", self)
        self.close_button.setObjectName("ghostAction")
        self.close_button.setAutoDefault(False)
        self.close_button.setAccessibleName("收起旁路问答")
        self.close_button.setToolTip("收起旁路面板；可通过顶栏「展开旁路」或 /btw 恢复本地历史，不调用模型")
        self.close_button.clicked.connect(self._on_close)
        self._head_layout.addWidget(self.close_button, 0)
        lay.addLayout(self._head_layout)

        self.reading = QTextBrowser(self)
        self.reading.setObjectName("sideQuestionReading")
        self.reading.setFrameShape(QFrame.Shape.NoFrame)
        self.reading.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.reading.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.reading.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.reading.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.reading.setOpenExternalLinks(False)
        self.reading.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.reading.setMinimumHeight(36)
        self.reading.setAccessibleName("旁路问答正文")
        self._document = self.reading.document()
        self._document.setDocumentMargin(2)
        self._document.setDefaultFont(font(13, QFont.Weight.Normal))
        sb = self.reading.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll_value)
        sb.rangeChanged.connect(self._on_scroll_range_changed)
        sb.actionTriggered.connect(self._on_user_scroll_action)
        self.reading.installEventFilter(self)
        lay.addWidget(self.reading, 1)

        self.attribution_label = QLabel(self)
        self.attribution_label.setObjectName("sideQuestionAttribution")
        self.attribution_label.setWordWrap(True)
        lay.addWidget(self.attribution_label)

        self._side_busy = False
        self.follow_row = QWidget(self)
        fr_lay = QHBoxLayout(self.follow_row)
        fr_lay.setContentsMargins(0, 4, 0, 0)
        fr_lay.setSpacing(6)
        self.follow_edit = QLineEdit(self.follow_row)
        self.follow_edit.setObjectName("sideFollowEdit")
        self.follow_edit.setAccessibleName("旁路追问输入")
        self.follow_edit.setPlaceholderText("追问旁路（只读）…")
        self.follow_edit.returnPressed.connect(self._emit_follow)
        self.follow_edit.textChanged.connect(self._sync_follow_send)
        self.follow_edit.installEventFilter(self)
        fr_lay.addWidget(self.follow_edit, 1)
        self.follow_send_btn = QPushButton("发送", self.follow_row)
        self.follow_send_btn.setObjectName("primarySmall")
        self.follow_send_btn.setAutoDefault(False)
        self.follow_send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.follow_send_btn.setAccessibleName("发送旁路追问")
        self.follow_send_btn.clicked.connect(self._emit_follow)
        fr_lay.addWidget(self.follow_send_btn, 0)
        self.follow_row.setVisible(False)
        lay.addWidget(self.follow_row)

        self._max_reading = 360
        self._compact = False
        self._result: SideQuestionResult | None = None
        self.turn_views: list[SideTurn] = []
        self._turn_starts: list[int] = []
        self._restoring_scroll = False
        self._follow_tail = True
        self._unread_new = False
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._run_layout_pass)
        self._layout_mode: str | None = None
        self._layout_anchor: dict | None = None
        self._layout_pass = 0
        self._resize_origin_w: int | None = None
        self.narrow_height_provider = None
        self.hide()

    def _emit_follow(self):
        q = self.follow_edit.text().strip()
        if q and self.follow_send_btn.isEnabled():
            self.ask_requested.emit(q)

    def _sync_follow_send(self):
        enabled = bool(self.follow_edit.text().strip()) and not self._side_busy
        self.follow_send_btn.setEnabled(enabled)

    def _on_close(self):
        self.hide()
        self.closed.emit()

    def has_history(self) -> bool:
        return bool(self.turn_views)

    def has_unread_new(self) -> bool:
        return bool(self._unread_new or self.new_content_button.isVisibleTo(self))

    def result(self) -> SideQuestionResult | None:
        return self._result

    def question_text(self) -> str:
        return self.turn_views[-1].question if self.turn_views else ""

    def answer_text(self) -> str:
        return self.turn_views[-1].answer if self.turn_views else ""

    def set_compact_layout(self, compact: bool):
        compact = bool(compact)
        self._compact = compact
        if hasattr(self, "follow_row"):
            self.follow_row.setVisible(not compact)
        if compact:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            self.layout().setContentsMargins(12, 8, 12, 8)
            self.layout().setSpacing(5)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self.layout().setContentsMargins(14, 11, 12, 11)
            self.layout().setSpacing(6)
            self.reading.setMinimumHeight(60)
            self.reading.setMaximumHeight(16777215)
        self.hint_label.setText("只读 · 不影响主任务")
        self._sync_header_labels()

    def _sync_header_labels(self):
        compact_or_overlay = self._compact or self.new_content_button.isVisibleTo(self)
        self.hint_label.setVisible(not compact_or_overlay)

    def set_max_reading(self, max_h: int):
        self._max_reading = max(32, int(max_h))
        if self._compact:
            self.set_reading_height(self._max_reading)

    def set_reading_height(self, height_px: int):
        h = max(32, int(height_px))
        self._max_reading = h
        self.reading.setMinimumHeight(h)
        self.reading.setMaximumHeight(h)
        self.reading.updateGeometry()
        self.updateGeometry()

    def chrome_height(self) -> int:
        m = self.layout().contentsMargins()
        head_h = self._head_layout.sizeHint().height()
        attr_h = 0
        if not self.attribution_label.isHidden():
            vp_w = max(140, self.reading.viewport().width())
            attr_h = max(self.attribution_label.sizeHint().height(), self.attribution_label.heightForWidth(vp_w))
        follow_h = self.follow_row.sizeHint().height() if (hasattr(self, "follow_row") and self.follow_row.isVisible()) else 0
        blocks = 2 + (1 if attr_h else 0) + (1 if follow_h else 0)
        spacing = max(0, blocks - 1) * self.layout().spacing()
        return m.top() + m.bottom() + int(head_h) + int(attr_h) + int(follow_h) + int(spacing)

    def _same_session_scope(self, result: SideQuestionResult) -> bool:
        prev = self._result
        if prev is None:
            return False
        if prev.sideSessionId and result.sideSessionId and prev.sideSessionId != result.sideSessionId:
            return False
        if prev.sideBranchId and result.sideBranchId and prev.sideBranchId != result.sideBranchId:
            return False
        return True

    def _turns(self, result: SideQuestionResult) -> list[SideTurn]:
        current = SideTurn.from_value({
            "question": result.question,
            "answer": result.answer,
            "error": result.error,
            "status": result.status,
        })
        if result.history:
            history_turns = [SideTurn.from_value(t) for t in result.history]
            if history_turns and history_turns[-1].question == current.question:
                return history_turns[:-1] + [current]
            return history_turns + [current]
        if self._same_session_scope(result) and self.turn_views:
            prior = list(self.turn_views)
            if prior[-1].question == current.question:
                return prior[:-1] + [current]
            return prior + [current]
        return [current]

    @staticmethod
    def _format(f: QFont, color: str) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setFont(f)
        fmt.setForeground(QColor(color))
        return fmt

    def _insert_turn_blocks(self, cursor: QTextCursor, turn: SideTurn, *, document_start: bool):
        owner = self._format(font(11, QFont.Weight.Medium), C["muted"])
        fish_owner = self._format(font(11, QFont.Weight.Medium), C["accent_deep"])
        question_fmt_char = self._format(font(13, QFont.Weight.Medium), C["ink"])
        error_fmt_char = self._format(font(12, QFont.Weight.Normal), C["danger"])
        muted_err_fmt_char = self._format(font(12, QFont.Weight.Normal), C["muted"])

        label_fmt = QTextBlockFormat()
        label_fmt.setTopMargin(0 if document_start else 16)
        label_fmt.setBottomMargin(2)
        question_fmt = QTextBlockFormat()
        question_fmt.setTopMargin(0)
        question_fmt.setBottomMargin(5)

        if document_start:
            cursor.setBlockFormat(label_fmt)
        else:
            cursor.insertBlock(label_fmt)
        if turn.question:
            cursor.insertText("你", owner)
            cursor.insertBlock(question_fmt)
            cursor.insertText(turn.question, question_fmt_char)

        err = clean_side_error(turn.error)
        if turn.status == "cancelled" and err in ("", "cancelled"):
            err = ""
        if turn.answer or err:
            al_fmt = QTextBlockFormat()
            al_fmt.setTopMargin(1)
            al_fmt.setBottomMargin(2)
            cursor.insertBlock(al_fmt)
            cursor.insertText("肥鱼", fish_owner)
            if turn.answer:
                body_fmt = QTextBlockFormat()
                body_fmt.setTopMargin(0)
                body_fmt.setBottomMargin(4)
                cursor.insertBlock(body_fmt)
                cursor.insertFragment(QTextDocumentFragment.fromHtml(render_markdown_html(turn.answer, line_height_pct=152)))
            else:
                body_fmt = QTextBlockFormat()
                body_fmt.setTopMargin(0)
                body_fmt.setBottomMargin(4)
                cursor.insertBlock(body_fmt)
                cursor.insertText(err, muted_err_fmt_char if turn.status == "cancelled" else error_fmt_char)
        elif turn.status == "cancelled":
            note_fmt = QTextBlockFormat()
            note_fmt.setTopMargin(0)
            note_fmt.setBottomMargin(4)
            cursor.insertBlock(note_fmt)
            cursor.insertText("（本轮已取消）", muted_err_fmt_char)

    def _write_tail(self, common: int, tail: list[SideTurn]):
        doc = self._document
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        max_pos = max(0, doc.characterCount() - 1)
        append_only = common >= len(self._turn_starts) and bool(tail)
        start_pos = max_pos if append_only else self._turn_starts[common]
        start_pos = max(0, min(int(start_pos), max_pos))
        cursor.setPosition(start_pos)
        if not append_only:
            cursor.setPosition(max_pos, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.clearSelection()
        new_starts = list(self._turn_starts[:common]) if not append_only else list(self._turn_starts)
        for idx, turn in enumerate(tail):
            at_start = (len(new_starts) == 0 and cursor.position() <= 1)
            record_pos = cursor.position()
            self._insert_turn_blocks(cursor, turn, document_start=at_start)
            new_starts.append(record_pos)
        cursor.endEditBlock()
        self._document.setDefaultFont(font(13, QFont.Weight.Normal))
        apply_proportional_line_height(self._document, 126)
        self._turn_starts = new_starts

    def _block_doc_y(self, pos: int) -> float:
        doc = self._document
        block = doc.findBlock(max(0, min(int(pos), max(0, doc.characterCount() - 1))))
        return float(doc.documentLayout().blockBoundingRect(block).top())

    def _at_bottom(self) -> bool:
        sb = self.reading.verticalScrollBar()
        return sb.maximum() <= 0 or sb.value() >= sb.maximum() - _BOTTOM_TOLERANCE_PX

    def _capture_read_state(self) -> dict:
        sb = self.reading.verticalScrollBar()
        top_pos = self.reading.cursorForPosition(QPoint(6, 6)).position()
        sel = self.reading.textCursor()
        return {
            "at_bottom": self._at_bottom(),
            "pos": int(top_pos),
            "rel_y": self._block_doc_y(int(top_pos)) - sb.value(),
            "sel": (int(sel.anchor()), int(sel.position())),
        }

    def _apply_anchor_state(self, state: dict):
        self._restoring_scroll = True
        try:
            doc = self._document
            max_pos = max(0, doc.characterCount() - 1)
            cur = QTextCursor(doc)
            a, p = state["sel"]
            cur.setPosition(max(0, min(int(a), max_pos)))
            cur.setPosition(max(0, min(int(p), max_pos)), QTextCursor.MoveMode.KeepAnchor)
            self.reading.setTextCursor(cur)
            pos = max(0, min(int(state["pos"]), max_pos))
            target = int(round(self._block_doc_y(pos) - float(state["rel_y"])))
            sb = self.reading.verticalScrollBar()
            sb.setValue(max(0, min(sb.maximum(), target)))
        finally:
            self._restoring_scroll = False

    def _apply_bottom(self):
        self._restoring_scroll = True
        try:
            sb = self.reading.verticalScrollBar()
            sb.setValue(sb.maximum())
            self._unread_new = False
            self.new_content_button.hide()
        finally:
            self._restoring_scroll = False

    def request_layout_sync(self, mode: str | None = None, anchor: dict | None = None, *, replace: bool = False):
        if mode == "anchor" and self._layout_mode == "anchor" and self._layout_anchor is not None and not replace:
            pass
        elif mode is not None:
            self._layout_mode = mode
            self._layout_anchor = anchor if mode == "anchor" else None
        self._layout_pass = 0
        self._layout_timer.start(0)

    def _run_layout_pass(self):
        if self._compact and self.narrow_height_provider is not None and not self.isHidden():
            self.set_reading_height(int(self.narrow_height_provider()))
        if self._layout_mode == "bottom":
            self._apply_bottom()
        elif self._layout_mode == "anchor" and self._layout_anchor is not None:
            self._apply_anchor_state(self._layout_anchor)
        self._layout_pass += 1
        budget = 1 if self._layout_mode == "bottom" else 3
        if self._layout_pass < budget:
            self._layout_timer.start(0)
        else:
            self._layout_mode = None
            self._layout_anchor = None
            self._resize_origin_w = None

    def _on_user_scroll_action(self, _action: int):
        if self._restoring_scroll:
            return
        self._layout_timer.stop()
        self._layout_mode = None
        self._layout_anchor = None
        self._follow_tail = self._at_bottom()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "follow_edit", None) and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                comp = getattr(self.window(), "composer", None)
                edit = getattr(comp, "edit", None)
                if edit is not None:
                    edit.setFocus(Qt.FocusReason.OtherFocusReason)
                return True
        if obj is self.new_content_button and event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self._sync_header_labels()
        if obj is self.reading and event.type() in (QEvent.Type.Wheel, QEvent.Type.KeyPress):
            is_nav = True
            if event.type() == QEvent.Type.KeyPress and event.key() not in (
                Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                Qt.Key.Key_Home, Qt.Key.Key_End,
            ):
                is_nav = False
            if is_nav and not self._restoring_scroll:
                QTimer.singleShot(0, self._note_user_native_scroll)
        if obj is self.reading and event.type() == QEvent.Type.Resize and self.turn_views and not self._restoring_scroll:
            width = self.reading.viewport().width()
            old_w = self._resize_origin_w
            if old_w is None or width != old_w:
                if self._layout_mode != "bottom" and not (self._layout_timer.isActive() and self._layout_mode == "anchor"):
                    self.request_layout_sync("anchor", self._capture_read_state())
                self._resize_origin_w = width
        return super().eventFilter(obj, event)

    def _note_user_native_scroll(self):
        if self._restoring_scroll:
            return
        self._layout_timer.stop()
        self._layout_mode = None
        self._layout_anchor = None
        self._follow_tail = self._at_bottom()
        if self._follow_tail:
            self._unread_new = False
            self.new_content_button.hide()

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int):
        if self._follow_tail and not self._restoring_scroll:
            self._restoring_scroll = True
            try:
                self.reading.verticalScrollBar().setValue(_maximum)
            finally:
                self._restoring_scroll = False

    def _on_scroll_value(self, _value: int):
        if self._restoring_scroll:
            return
        if self._at_bottom():
            self._follow_tail = True
            self._unread_new = False
            self.new_content_button.hide()
        else:
            self._follow_tail = False

    def jump_to_latest(self):
        self._follow_tail = True
        self._apply_bottom()
        self.request_layout_sync("bottom")

    def apply_result(self, value, *, reveal: bool = True) -> None:
        result = SideQuestionResult.from_value(value)
        first = not self.turn_views
        turns = self._turns(result)
        state = self._capture_read_state()
        content_changed = turns != self.turn_views
        if content_changed:
            common = 0
            limit = min(len(self.turn_views), len(turns))
            while common < limit and self.turn_views[common] == turns[common]:
                common += 1
            self._write_tail(common, turns[common:])
        self.turn_views = turns
        self._result = result

        pending = result.status in {"running", "pending", "waiting", "streaming"} and not result.answer and not result.error
        cancelling = result.status == "cancelling" and not result.answer and not result.error
        self.cancel_button.setVisible(pending)
        self.cancel_button.setEnabled(pending)
        self._side_busy = bool(pending or cancelling)
        self.follow_edit.setPlaceholderText(
            "旁路正在回答，答完可继续追问…" if self._side_busy
            else "追问旁路（只读）…")
        self._sync_follow_send()
        self.title_label.setText("旁路问答")
        self.attribution_label.setText(self._attribution(result, pending=pending, count=len(turns), cancelling=cancelling))
        self.attribution_label.setVisible(bool(self.attribution_label.text()))
        self.attribution_label.setToolTip(str((result.cache or {}).get("demoLabel") or ""))
        self.setAccessibleDescription("\n".join(
            f"第 {i} 轮，你：{t.question}。{t.answer or t.error or ''}" for i, t in enumerate(turns, 1)
        ))

        if content_changed or first:
            if state["at_bottom"] or first:
                self._follow_tail = True
                self._unread_new = False
                self.new_content_button.hide()
                self.request_layout_sync("bottom")
            else:
                self._follow_tail = False
                self._unread_new = True
                self.request_layout_sync("anchor", state, replace=True)
        if reveal:
            self.show()
            if self._unread_new and content_changed and not state["at_bottom"]:
                self.new_content_button.setVisible(True)
            elif not self._unread_new:
                self.new_content_button.hide()
        elif self._unread_new and content_changed:
            self.new_content_button.setVisible(not self.isHidden())
        self._sync_header_labels()

    @staticmethod
    def _attribution(result: SideQuestionResult, *, pending: bool, count: int, cancelling: bool = False) -> str:
        parts = []
        if cancelling:
            parts.append("正在取消…")
        elif pending:
            parts.append("等待回答 · 主任务继续")
        elif result.status:
            parts.append({
                "completed": "已回答",
                "failed": "未完成",
                "cancelled": "已取消",
            }.get(result.status, result.status))
        if count > 1:
            parts.append(f"共 {count} 轮")
        return " · ".join(parts)

    def clear_history(self):
        self._layout_timer.stop()
        self._layout_mode = None
        self._layout_anchor = None
        self._document.clear()
        self._document.setDefaultFont(font(13, QFont.Weight.Normal))
        self._turn_starts = []
        self.turn_views = []
        self._result = None
        self._unread_new = False
        self._follow_tail = True
        self.new_content_button.hide()
        self.cancel_button.hide()
        self._side_busy = False
        self.follow_edit.clear()
        self._sync_follow_send()
        self.attribution_label.clear()


class SideQuestionHost(QObject):
    def __init__(self, window, right_host: QWidget, right_lay: QVBoxLayout,
                 bottom_host: QWidget, bottom_lay: QVBoxLayout) -> None:
        super().__init__(window)
        self._window = window
        self.right_host = right_host
        self._right_lay = right_lay
        self.bottom_host = bottom_host
        self._bottom_lay = bottom_lay
        self.panel = SideQuestionPanel(right_host)
        self.panel.narrow_height_provider = self._narrow_target_reading_height
        self._right_lay.insertWidget(0, self.panel, 1)
        self._user_collapsed = False
        self._new_arrived_while_collapsed = False
        self._new_failed_while_collapsed = False
        self._placement = "right"
        self.panel.closed.connect(self.collapse)
        if hasattr(window, "composer"):
            window.composer.installEventFilter(self)
            window.composer.edit.textChanged.connect(self._on_composer_text_changed)
        self.reopen_button: QPushButton | None = None
        if hasattr(window, "page_stack"):
            window.page_stack.currentChanged.connect(lambda _i: self._sync_reopen_entry())
        self.bottom_host.setVisible(False)
        self.right_host.setVisible(False)
        self.fit()

    def placement(self) -> str:
        return self._placement

    def has_cached_history(self) -> bool:
        return self.panel.has_history()

    def show_result(self, value) -> None:
        parsed = SideQuestionResult.from_value(value)
        if parsed.status in _PENDING_STATUSES and self._user_collapsed:
            self._user_collapsed = False
        if self._user_collapsed and self.panel.isHidden():
            prev_answer = self.panel.answer_text()
            prev_status = self.panel.result().status if self.panel.result() else ""
            self.panel.apply_result(parsed, reveal=False)
            self.panel.hide()
            self.panel._layout_timer.stop()
            if parsed.status == "completed" and (parsed.answer or parsed.status != prev_status or parsed.answer != prev_answer):
                if parsed.status == "completed" and (parsed.answer != prev_answer or prev_status != "completed"):
                    self._new_arrived_while_collapsed = True
            if parsed.status == "failed":
                self._new_failed_while_collapsed = True
            self.fit()
            self._sync_reopen_entry()
            return
        self.panel.apply_result(parsed, reveal=True)
        if not self._user_collapsed:
            self._new_arrived_while_collapsed = False
            self._new_failed_while_collapsed = False
        self.fit()
        self._sync_reopen_entry()

    def collapse(self) -> None:
        self._user_collapsed = True
        self.panel._layout_timer.stop()
        self.panel.hide()
        self._sync_hosts()
        self.right_host.updateGeometry()
        self.bottom_host.updateGeometry()
        self._sync_reopen_entry()

    def restore(self) -> bool:
        if not self.panel.has_history():
            return False
        self._user_collapsed = False
        self.panel.show()
        self.fit()
        if self.panel.has_unread_new() and not self.panel._at_bottom():
            self.panel.new_content_button.show()
        elif not self._new_arrived_while_collapsed and not self._new_failed_while_collapsed and not self.panel.has_unread_new():
            self.panel.new_content_button.hide()
        self._new_arrived_while_collapsed = False
        self._new_failed_while_collapsed = False
        self._sync_reopen_entry()
        return True

    def hide(self) -> None:
        self._user_collapsed = False
        self._new_arrived_while_collapsed = False
        self._new_failed_while_collapsed = False
        self.panel.clear_history()
        self.panel.hide()
        self._sync_hosts()
        self._sync_reopen_entry()

    def _sync_hosts(self) -> None:
        shown = not self.panel.isHidden()
        self.right_host.setVisible(shown and self._placement == "right")
        self.bottom_host.setVisible(shown and self._placement == "composer")

    def _page_is_conversation(self) -> bool:
        page_stack = getattr(self._window, "page_stack", None)
        main_page = getattr(self._window, "main_page", None)
        return page_stack is None or page_stack.currentWidget() is main_page

    def _ensure_reopen_button(self) -> QPushButton:
        if self.reopen_button is not None:
            return self.reopen_button
        header = self._window.header
        btn = QPushButton("展开旁路", header)
        btn.setObjectName("sideReopenBtn")
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(28)
        btn.setToolTip("展开已收起的旁路历史（也可输入 /btw；只读本地缓存，不调用模型）")
        btn.setAccessibleName("展开旁路问答")
        btn.clicked.connect(self.restore)
        btn.hide()
        row = header.layout()
        anchor = getattr(header, "ws_btn", None)
        idx = row.indexOf(anchor) if anchor is not None else row.count()
        row.insertWidget(max(0, idx), btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.reopen_button = btn
        return btn

    def _sync_reopen_entry(self) -> None:
        btn = self._ensure_reopen_button()
        should_show = (
            self.panel.isHidden()
            and self.panel.has_history()
            and self._user_collapsed
            and self._page_is_conversation()
        )
        if should_show:
            if self._new_arrived_while_collapsed:
                btn.setText("旁路有新回答")
            elif self._new_failed_while_collapsed:
                btn.setText("旁路有更新")
            else:
                btn.setText("展开旁路")
        btn.setVisible(should_show)

    def _narrow_target_reading_height(self) -> int:
        main_col = getattr(self._window, "chat_primary", None)
        page_h = int(main_col.height()) if main_col is not None else int(self._window.height() - 52)
        if page_h <= 0:
            page_h = max(320, int(self._window.height() - 52))
        comp = self._window.composer
        comp_axis = self._window.composer_axis
        comp_h = max(int(comp.sizeHint().height()), int(comp.minimumHeight()))
        if comp.height() > comp_h:
            comp_h = int(comp.height())
        ca_m = comp_axis.layout().contentsMargins()
        comp_axis_h = comp_h + ca_m.top() + ca_m.bottom() + 4

        da = getattr(self._window, "decision_axis", None)
        da_h = int(da.height()) if da is not None and da.isVisible() else 0

        m = self.bottom_host.layout().contentsMargins()
        non_reading = self.panel.chrome_height() + m.top() + m.bottom() + 4
        main_floor = min(210, max(170, int(page_h * 0.40))) if da_h == 0 else MIN_MESSAGE_AREA
        max_panel_total = page_h - main_floor - comp_axis_h - da_h - 6
        max_reading = max(32, int(max_panel_total - non_reading))
        share_cap = max(72, min(132, int(page_h * 0.24)))
        doc_h = int(self.panel.reading.document().size().height())
        content_target = max(44, min(share_cap, doc_h + 8)) if doc_h > 0 else share_cap
        return max(32, min(max_reading, int(content_target)))

    def _on_composer_text_changed(self):
        if self._placement == "composer" and not self.panel.isHidden():
            self.panel.request_layout_sync("anchor", self.panel._capture_read_state())

    def eventFilter(self, obj, event):
        if (hasattr(self._window, "composer") and obj is self._window.composer
                and event.type() == QEvent.Type.Resize):
            if self._placement == "composer" and not self.panel.isHidden() and not self.panel._layout_timer.isActive():
                self.panel.request_layout_sync("anchor", self.panel._capture_read_state())
        return super().eventFilter(obj, event)

    def fit(self) -> None:
        shown = not self.panel.isHidden()
        sidebar = getattr(self._window, "sidebar", None)
        side_w = int(sidebar.width()) if sidebar is not None and sidebar.isVisible() else 0
        wide = (self._window.width() - side_w) >= 980
        target = "right" if wide else "composer"
        target_changed = target != self._placement
        self._placement = target

        if target == "right":
            if self.panel.parentWidget() is not self.right_host:
                self._bottom_lay.removeWidget(self.panel)
                self.panel.setParent(self.right_host)
                self._right_lay.insertWidget(0, self.panel, 1)
            self.panel.set_compact_layout(False)
            self.panel.setMaximumWidth(16777215)
            self.panel.setMinimumHeight(165)
        else:
            if self.panel.parentWidget() is not self.bottom_host:
                self._right_lay.removeWidget(self.panel)
                self.panel.setParent(self.bottom_host)
                self._bottom_lay.insertWidget(0, self.panel)
            self.panel.set_compact_layout(True)
            self.panel.setMinimumHeight(0)
            self.panel.setMaximumWidth(16777215)

        self._sync_hosts()
        self.panel.updateGeometry()
        self.right_host.updateGeometry()
        self.bottom_host.updateGeometry()
        self._sync_reopen_entry()
        if not shown:
            return
        if target == "composer":
            target_h = self._narrow_target_reading_height()
            if target_h != self.panel.reading.height() or target_changed:
                anchor = None if self.panel._follow_tail else self.panel._capture_read_state()
                self.panel.set_reading_height(target_h)
                mode = "bottom" if self.panel._follow_tail else ("anchor" if anchor is not None else None)
                self.panel.request_layout_sync(mode, anchor, replace=False)
        elif target_changed and not self.panel._layout_timer.isActive():
            self.panel.request_layout_sync("bottom" if self.panel._follow_tail else None)
