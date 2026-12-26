# -*- coding: utf-8 -*-
"""非模态 /btw 旁路问答的独立展示组件。

本模块不调用会话后端。主控把 SideQuestionResult 交给 show_result；等待、回答与
失败都只投影传入事实，旁路不进入子任务树，也没有合入动作。收起恢复只回放本地已缓存
投影，不触发新的模型调用。
"""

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
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import cards, motion, theme

WIDE_MIN_WIDTH = 1180
SIDE_COLUMN_WIDTH = 360
_BOTTOM_TOLERANCE_PX = 8
_PENDING_STATUSES = frozenset({"running", "pending", "waiting", "streaming", "cancelling"})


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
        if not isinstance(value, Mapping):
            raise TypeError("旁路结果必须是 SideQuestionResult 或同形字典")
        names = cls.__dataclass_fields__
        unknown = set(value) - set(names)
        if unknown:
            raise ValueError(f"旁路结果包含未知字段：{sorted(unknown)}")
        return cls(**{
            name: value[name] if name in value else (
                {} if name in {"usage", "cache"} else ([] if name == "history" else "")
            )
            for name in names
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
    """Read-only, continuous conversation projection beside the main task."""

    cancel_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-side-question")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("旁路问答，只读")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(16, 14, 16, 14)
        self._layout.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._head_layout = head
        self.identity_label = QLabel("旁路问答 · 只读", self)
        self.identity_label.setObjectName("assistant-side-question-identity")
        self.identity_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.Medium))
        head.addWidget(self.identity_label, 1)
        self.new_content_button = QPushButton("有新回答", self)
        self.new_content_button.setObjectName("assistant-side-question-new-content")
        self.new_content_button.setAutoDefault(False)
        self.new_content_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_content_button.setAccessibleName("跳到旁路最新回答")
        self.new_content_button.setToolTip("有新回答在下面；点击跳到最新回答（不影响模型执行）")
        self.new_content_button.clicked.connect(self.jump_to_latest)
        self.new_content_button.hide()
        head.addWidget(self.new_content_button, 0)
        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.setObjectName("assistant-side-question-cancel")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setAccessibleName("取消旁路问答")
        self.cancel_button.clicked.connect(
            lambda _checked=False: self.cancel_requested.emit())
        self.cancel_button.hide()
        head.addWidget(self.cancel_button, 0)
        self.close_button = QPushButton("收起", self)
        self.close_button.setObjectName("assistant-side-question-close")
        self.close_button.setAutoDefault(False)
        self.close_button.setAccessibleName("收起旁路问答")
        self.close_button.setToolTip("收起旁路栏；可通过顶栏「展开旁路」或输入 /btw 恢复，不调用模型")
        self.close_button.clicked.connect(self._on_close_clicked)
        head.addWidget(self.close_button, 0)
        self._layout.addLayout(head)

        self.reading = QTextBrowser(self)
        self.reading.setObjectName("assistant-side-question-reading")
        self.reading.setFrameShape(QFrame.Shape.NoFrame)
        self.reading.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.reading.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.reading.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.reading.setOpenExternalLinks(False)
        self.reading.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.reading.setAccessibleName("旁路问答正文")
        self.reading.setMinimumHeight(48)
        self._document = self.reading.document()
        self._document.setDefaultFont(theme.sans_font(theme.BODY_PX, QFont.Weight.Normal))
        self.reading.verticalScrollBar().valueChanged.connect(self._on_scroll_value)
        self.reading.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        self.reading.verticalScrollBar().actionTriggered.connect(self._on_user_scroll_action)
        self.reading.installEventFilter(self)
        self._layout.addWidget(self.reading, 1)
        self.attribution_label = QLabel(self)
        self.attribution_label.setObjectName("assistant-side-question-attribution")
        self.attribution_label.setWordWrap(True)
        self.attribution_label.setFont(theme.sans_font(theme.DIAGNOSTIC_PX))
        self._layout.addWidget(self.attribution_label)
        self.identity_label.setToolTip("可连续追问和只读检查；主任务继续独立运行。")
        self.turn_views: list[SideTurn] = []
        self._turn_starts: list[int] = []
        self._result: SideQuestionResult | None = None
        self._compact = False
        self._restoring_scroll = False
        self._follow_tail = False
        self._unread_new = False
        self.narrow_height_provider = None
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._run_layout_pass)
        self._layout_mode: str | None = None
        self._layout_anchor: dict | None = None
        self._layout_pass = 0
        self._resize_origin_w: int | None = None
        self.hide()

    def _on_close_clicked(self) -> None:
        self.hide()
        self.close_requested.emit()

    def has_history(self) -> bool:
        return bool(self.turn_views)

    def has_unread_new(self) -> bool:
        return bool(self._unread_new or self.new_content_button.isVisibleTo(self))

    def set_compact_layout(self, compact: bool) -> None:
        compact = bool(compact)
        if self._compact == compact:
            return
        self._compact = compact
        if compact:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            self._layout.setContentsMargins(12, 10, 12, 10)
            self._layout.setSpacing(6)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self._layout.setContentsMargins(16, 14, 16, 14)
            self._layout.setSpacing(8)
            self.reading.setMinimumHeight(80)
            self.reading.setMaximumHeight(16777215)

    def set_reading_height(self, height_px: int) -> None:
        h = max(48, int(height_px))
        self.reading.setMinimumHeight(h)
        self.reading.setMaximumHeight(h)

    def chrome_height(self) -> int:
        m = self.layout().contentsMargins()
        head_h = self._head_layout.sizeHint().height()
        attr_h = self.attribution_label.sizeHint().height() if not self.attribution_label.isHidden() else 0
        visible_blocks = 2 + (1 if attr_h else 0)
        spacing = max(0, visible_blocks - 1) * self.layout().spacing()
        return m.top() + m.bottom() + int(head_h) + int(attr_h) + int(spacing)

    def result(self) -> SideQuestionResult | None:
        return self._result

    def question_text(self) -> str:
        return self.turn_views[-1].question if self.turn_views else ""

    def answer_text(self) -> str:
        return self.turn_views[-1].answer if self.turn_views else ""

    def error_text(self) -> str:
        if not self.turn_views:
            return ""
        turn = self.turn_views[-1]
        if turn.status == "cancelled" and turn.error in ("", "cancelled"):
            return ""
        return turn.error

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
        history_turns = [SideTurn.from_value(turn) for turn in result.history]
        current = SideTurn.from_value({
            "question": result.question,
            "answer": result.answer,
            "error": result.error,
            "status": result.status,
        })
        if history_turns:
            return history_turns if history_turns[-1] == current else history_turns + [current]
        if self._same_session_scope(result) and self.turn_views:
            prior = [turn for turn in self.turn_views if turn.status == "completed"]
            if prior:
                if prior[-1].question == current.question:
                    return prior if prior[-1] == current else prior[:-1] + [current]
                return prior + [current]
        return [current]

    @staticmethod
    def _format(font: QFont, color: str) -> QTextCharFormat:
        value = QTextCharFormat()
        value.setFont(font)
        value.setForeground(QColor(color))
        return value

    def _insert_turn_blocks(self, cursor: QTextCursor, turn: SideTurn, *, document_start: bool) -> None:
        owner = self._format(
            theme.sans_font(theme.AUX_PX, QFont.Weight.Medium), theme.INK_3)
        question = self._format(
            theme.sans_font(theme.LIST_TITLE_PX, QFont.Weight.Medium), theme.INK)

        label_fmt = QTextBlockFormat()
        label_fmt.setTopMargin(0 if document_start else 16)
        label_fmt.setBottomMargin(2)
        question_fmt = QTextBlockFormat()
        question_fmt.setTopMargin(0)
        question_fmt.setBottomMargin(6)

        if document_start:
            cursor.setBlockFormat(label_fmt)
        else:
            cursor.insertBlock(label_fmt)
        if turn.question:
            cursor.insertText("你", owner)
            cursor.insertBlock(question_fmt)
            cursor.insertText(turn.question, question)

        error = turn.error
        if turn.status == "cancelled" and error in ("", "cancelled"):
            error = ""
        if turn.answer or error:
            answer_label_fmt = QTextBlockFormat()
            answer_label_fmt.setTopMargin(2)
            answer_label_fmt.setBottomMargin(2)
            cursor.insertBlock(answer_label_fmt)
            cursor.insertText("肥鱼", owner)
            if turn.answer:
                answer_fmt = QTextBlockFormat()
                answer_fmt.setTopMargin(0)
                answer_fmt.setBottomMargin(4)
                cursor.insertBlock(answer_fmt)
                cursor.insertFragment(QTextDocumentFragment.fromHtml(
                    cards._workbench_html(turn.answer)))
            else:
                fail_fmt = QTextBlockFormat()
                fail_fmt.setTopMargin(0)
                fail_fmt.setBottomMargin(4)
                cursor.insertBlock(fail_fmt)
                cursor.insertText(error, self._format(
                    theme.sans_font(theme.LIST_TITLE_PX, QFont.Weight.Normal),
                    theme.FAIL_TEXT,
                ))

    def _write_tail(self, common: int, tail: list[SideTurn]) -> None:
        doc = self._document
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        max_pos = max(0, doc.characterCount() - 1)
        append_only = common >= len(self._turn_starts) and tail
        start_pos = max_pos if append_only else self._turn_starts[common]
        start_pos = max(0, min(int(start_pos), max_pos))
        cursor.setPosition(start_pos)
        if not append_only:
            cursor.setPosition(max_pos, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.clearSelection()
        new_starts = self._turn_starts[:common] if not append_only else list(self._turn_starts)
        first = True
        for turn in tail:
            at_doc_start = (common == 0 and first) and max_pos <= 1
            record_pos = cursor.position()
            self._insert_turn_blocks(cursor, turn, document_start=at_doc_start)
            new_starts.append(record_pos)
            first = False
        cursor.endEditBlock()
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

    def _apply_anchor_state(self, state: dict) -> None:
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

    def _apply_bottom(self) -> None:
        self._restoring_scroll = True
        try:
            sb = self.reading.verticalScrollBar()
            sb.setValue(sb.maximum())
            self._unread_new = False
            self.new_content_button.hide()
        finally:
            self._restoring_scroll = False

    def request_layout_sync(self, mode: str | None = None, anchor: dict | None = None, *, replace: bool = False) -> None:
        if mode == "anchor" and self._layout_mode == "anchor" and self._layout_anchor is not None and not replace:
            pass  # 同一轮重排只保留最早捕获的 pristine 锚点
        elif mode is not None:
            self._layout_mode = mode
            self._layout_anchor = anchor if mode == "anchor" else None
        self._layout_pass = 0
        self._layout_timer.start(0)

    def _run_layout_pass(self) -> None:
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

    def _on_user_scroll_action(self, _action: int) -> None:
        if self._restoring_scroll:
            return
        self._layout_timer.stop()
        self._layout_mode = None
        self._layout_anchor = None
        self._follow_tail = self._at_bottom()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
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

    def _note_user_native_scroll(self) -> None:
        if self._restoring_scroll:
            return
        self._layout_timer.stop()
        self._layout_mode = None
        self._layout_anchor = None
        self._follow_tail = self._at_bottom()
        if self._follow_tail:
            self._unread_new = False
            self.new_content_button.hide()

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._follow_tail and not self._restoring_scroll:
            self._restoring_scroll = True
            try:
                self.reading.verticalScrollBar().setValue(_maximum)
            finally:
                self._restoring_scroll = False

    def _on_scroll_value(self, _value: int) -> None:
        if self._restoring_scroll:
            return
        if self._at_bottom():
            self._follow_tail = True
            self._unread_new = False
            self.new_content_button.hide()
        else:
            self._follow_tail = False

    def jump_to_latest(self) -> None:
        self._follow_tail = True
        self._apply_bottom()
        self.request_layout_sync("bottom")

    def apply_result(self, value, *, reveal: bool = True) -> None:
        result = SideQuestionResult.from_value(value)
        appearing = self.isHidden()
        old_turns = list(self.turn_views)
        turns = self._turns(result)
        state = self._capture_read_state()
        content_changed = turns != old_turns
        if content_changed:
            common = 0
            limit = min(len(old_turns), len(turns))
            while common < limit and old_turns[common] == turns[common]:
                common += 1
            self._write_tail(common, turns[common:])
        self.turn_views = turns
        self._result = result

        pending = (result.status in {"running", "pending", "waiting", "streaming"}
                   and not result.answer and not result.error)
        cancelling = (result.status == "cancelling"
                      and not result.answer and not result.error)
        self.cancel_button.setVisible(pending)
        self.attribution_label.setText(self._attribution(result, pending=pending))
        self.attribution_label.setVisible(bool(self.attribution_label.text()))
        self.reading.setToolTip(self._details(result))
        accessible = []
        for index, turn in enumerate(turns, 1):
            accessible.append(f"第 {index} 轮，你：{turn.question}")
            answer = turn.answer or turn.error
            if answer:
                accessible.append(f"肥鱼：{answer}")
        if cancelling:
            accessible.append("正在取消旁路回答")
        self.setAccessibleDescription("\n".join(accessible))

        if content_changed:
            if state["at_bottom"]:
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
            if not self._at_bottom() and self._unread_new and content_changed:
                self.new_content_button.show()
            elif not self._unread_new:
                self.new_content_button.hide()
            if appearing:
                motion.fade_in(self)
        elif self._unread_new and content_changed:
            self.new_content_button.setVisible(not self.isHidden())

    @staticmethod
    def _attribution(result: SideQuestionResult, *, pending: bool) -> str:
        parts = []
        if result.status == "cancelling" and not result.answer and not result.error:
            parts.append("正在取消旁路回答")
        elif pending:
            parts.append("等待旁路回答")
        elif result.status:
            parts.append({"completed": "已回答", "failed": "未回答",
                          "cancelled": "已取消",
                          "cancelling": "正在取消旁路回答"}.get(
                              result.status, result.status))
        return "" if result.answer and result.status == "completed" else "".join(parts)

    @staticmethod
    def _details(result: SideQuestionResult) -> str:
        parts = []
        cache = result.cache or {}
        if cache.get("usedSnapshot"):
            source = str(cache.get("sourceTurnId") or "")
            parts.append(f"使用快照{f' · 来源 {source}' if source else ''}")
        usage = result.usage or {}
        input_tokens = usage.get("inputTokens")
        output_tokens = usage.get("outputTokens")
        if input_tokens is not None or output_tokens is not None:
            parts.append(f"输入 {input_tokens or 0} · 输出 {output_tokens or 0}")
        return " · ".join(parts)


class SideQuestionHost(QObject):
    """Own responsive placement only; the main stream and activity dock keep their hosts."""

    def __init__(self, panel, page_layout, bottom_layout, conversation_stack, bottom,
                 *, on_cancel=None) -> None:
        super().__init__(panel)
        self._window = panel
        self._bottom = bottom
        self._bottom_layout = bottom_layout
        self._on_cancel = on_cancel
        self._right_layout = QHBoxLayout()
        self._right_layout.setContentsMargins(0, 0, 0, 0)
        self._right_layout.setSpacing(0)
        primary = QWidget(panel.conversation_page)
        primary.setObjectName("assistant-conversation-primary")
        primary_layout = QVBoxLayout(primary)
        primary_layout.setContentsMargins(0, 0, 0, 0)
        primary_layout.setSpacing(0)
        page_layout.removeWidget(conversation_stack)
        page_layout.removeWidget(bottom)
        primary_layout.addWidget(conversation_stack, 1)
        primary_layout.addWidget(bottom)
        self.primary = primary
        self._right_layout.addWidget(primary, 1)
        self.right_host = QWidget(panel.conversation_page)
        self.right_host.setObjectName("assistant-side-question-right")
        self.right_host.setFixedWidth(SIDE_COLUMN_WIDTH)
        right_column = QVBoxLayout(self.right_host)
        right_column.setContentsMargins(0, 20, 20, 20)
        self._right_column = right_column
        self._right_layout.addWidget(self.right_host)
        page_layout.addLayout(self._right_layout, 1)
        self.panel = SideQuestionPanel(self.right_host)
        self.panel.narrow_height_provider = self._narrow_target_reading_height
        self._last_composer_min_h = int(self._window.composer.minimumHeight()) if hasattr(self._window, "composer") else 0
        if hasattr(self._window, "composer"):
            self._window.composer.installEventFilter(self)
        self._user_collapsed = False
        self._new_arrived_while_collapsed = False
        self.panel.close_requested.connect(self.collapse)
        if callable(self._on_cancel):
            self.panel.cancel_requested.connect(self._on_cancel)
        self._placement = ""
        self.right_host.hide()
        self.reopen_button: QPushButton | None = None
        stack = getattr(panel, "page_stack", None)
        if stack is not None and hasattr(stack, "currentChanged"):
            stack.currentChanged.connect(lambda _idx: self._sync_reopen_entry())
        self.fit()

    def placement(self) -> str:
        return self._placement

    def has_cached_history(self) -> bool:
        return self.panel.has_history()

    def show_result(self, result) -> None:
        parsed = SideQuestionResult.from_value(result)
        if parsed.status in _PENDING_STATUSES and self._user_collapsed:
            # 用户新发出一轮 /btw 是明确要求重新看到旁路。
            self._user_collapsed = False
        if self._user_collapsed and self.panel.isHidden():
            had_answer = self.panel.answer_text()
            self.panel.apply_result(parsed, reveal=False)
            if parsed.status == "completed" and parsed.answer and parsed.answer != had_answer:
                self._new_arrived_while_collapsed = True
            self.fit()
            self._sync_reopen_entry()
            return
        self.panel.apply_result(parsed)
        self._new_arrived_while_collapsed = False
        self.fit()
        self._sync_reopen_entry()

    def collapse(self) -> None:
        self._user_collapsed = True
        self.panel.hide()
        self.right_host.setVisible(False)
        self.panel.updateGeometry()
        self._bottom.updateGeometry()
        self.fit()
        self._sync_reopen_entry()

    def restore(self) -> bool:
        """恢复本地已缓存的旁路历史；不重建文档、不触碰滚动选择，也不调用模型。"""
        if not self.panel.has_history():
            return False
        self._user_collapsed = False
        self.panel.show()
        self.fit()
        self._sync_reopen_entry()
        if self.panel.has_unread_new():
            self.panel.new_content_button.setVisible(
                self.panel.new_content_button.isVisible() or self._new_arrived_while_collapsed)
            self._new_arrived_while_collapsed = False
        return True

    def _page_is_conversation(self) -> bool:
        stack = getattr(self._window, "page_stack", None)
        page = getattr(self._window, "conversation_page", None)
        return stack is None or stack.currentWidget() is page

    def _ensure_reopen_button(self) -> QPushButton:
        if self.reopen_button is not None:
            return self.reopen_button
        row = getattr(self._window, "_header_row", None)
        header = getattr(self._window, "header", self._window)
        btn = QPushButton("展开旁路", header)
        btn.setObjectName("assistant-side-question-reopen")
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(theme.BADGE_HEIGHT)
        btn.setAccessibleName("展开旁路问答（不调用模型）")
        btn.setToolTip("恢复已收起的旁路问答历史（也可输入 /btw；不调用模型）")
        btn.clicked.connect(self.restore)
        btn.setVisible(False)
        self.reopen_button = btn
        if row is not None and hasattr(row, "insertWidget"):
            anchor = getattr(self._window, "workspace_button", None)
            idx = row.indexOf(anchor) if anchor is not None else row.count() - 1
            row.insertWidget(max(0, idx), btn, 0, Qt.AlignmentFlag.AlignVCenter)
            if hasattr(self._window, "_elide_header_title"):
                self._window._elide_header_title()
        return btn

    def _sync_reopen_entry(self) -> None:
        btn = self._ensure_reopen_button()
        should_show = (
            self.panel.isHidden()
            and self.panel.has_history()
            and self._page_is_conversation()
        )
        if should_show:
            new_text = "旁路有新回答" if self._new_arrived_while_collapsed else "展开旁路"
            btn.setText(new_text)
            btn.setToolTip(
                "旁路在你收起期间有新回答，点击恢复查看（不调用模型）"
                if self._new_arrived_while_collapsed else btn.toolTip())
        btn.setVisible(should_show)
        if hasattr(self._window, "_elide_header_title"):
            self._window._elide_header_title()

    def _narrow_target_reading_height(self) -> int:
        page_h = int(self._window.conversation_page.height())
        if page_h <= 0:
            return max(96, min(180, (self._window.height() - 300) // 2))
        from .decision_dock import MIN_MESSAGE_AREA

        layout = self._bottom_layout
        margins = layout.contentsMargins()
        spacing = layout.spacing()
        visible_siblings = 0
        sibling_min_h = 0
        for idx in range(layout.count()):
            item = layout.itemAt(idx)
            w = item.widget() if item is not None else None
            if w is None or w is self.panel or not w.isVisibleTo(self._bottom):
                continue
            visible_siblings += 1
            if w is getattr(self._window, "composer", None):
                sibling_min_h += max(48, int(w.minimumHeight()))
            else:
                sibling_min_h += max(int(w.minimumHeight()), min(int(w.height()), int(w.sizeHint().height())))
        gaps = max(0, visible_siblings) * spacing  # +1 visible (panel) => visible_siblings gaps
        non_side_h = margins.top() + margins.bottom() + sibling_min_h + gaps
        bottom_budget = max(48, page_h - MIN_MESSAGE_AREA)
        max_reading = max(48, bottom_budget - non_side_h - self.panel.chrome_height() - 2)
        doc_h = int(self.panel.reading.document().size().height())
        content_target = max(72, doc_h + 8) if doc_h > 0 else max_reading
        return max(48, min(max_reading, content_target))

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        if (hasattr(self._window, "composer") and obj is self._window.composer
                and event.type() == QEvent.Type.Resize):
            min_h = int(self._window.composer.minimumHeight())
            if min_h != self._last_composer_min_h:
                self._last_composer_min_h = min_h
                if self._placement == "composer" and not self.panel.isHidden():
                    self.panel.request_layout_sync("anchor", self.panel._capture_read_state())
        return super().eventFilter(obj, event)

    def fit(self) -> None:
        shown = not self.panel.isHidden()
        wide = self._window.width() >= WIDE_MIN_WIDTH
        target = "right" if wide else "composer"
        if target == "right":
            self.panel.set_compact_layout(False)
            self.panel.reading.setMinimumHeight(80)
            self.panel.reading.setMaximumHeight(16777215)
        if target == self._placement:
            self.panel.set_compact_layout(target == "composer")
            self.right_host.setVisible(shown and wide)
            if target == "composer" and shown and not self.panel._layout_timer.isActive():
                mode = "bottom" if self.panel._follow_tail else None
                self.panel.request_layout_sync(mode)
            self._sync_reopen_entry()
            return
        self._placement = target
        if target == "right":
            self._bottom_layout.removeWidget(self.panel)
            self.panel.setParent(self.right_host)
            self.panel.setMaximumWidth(SIDE_COLUMN_WIDTH - 20)
            self._right_column.insertWidget(0, self.panel, 1)
            self._right_column.setStretch(0, 1)
            self.right_host.setVisible(not self.panel.isHidden())
        else:
            self._right_column.removeWidget(self.panel)
            self.right_host.hide()
            self.panel.setParent(self._bottom)
            self.panel.setMaximumWidth(16777215)
            self.panel.set_compact_layout(True)
            self._bottom_layout.insertWidget(0, self.panel)
        self.panel.setVisible(shown)
        self.right_host.setVisible(shown and wide)
        self.panel.updateGeometry()
        self._bottom.updateGeometry()
        self._sync_reopen_entry()
        if target == "composer" and shown:
            self.panel.request_layout_sync(None)


__all__ = ["SideQuestionHost", "SideQuestionPanel", "SideQuestionResult"]
