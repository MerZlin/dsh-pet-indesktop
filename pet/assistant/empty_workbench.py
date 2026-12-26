# -*- coding: utf-8 -*-
"""首屏工作入口：任务建议与首次连接提示。"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from . import theme
from .impression import ImpressionField

EMPTY_SIGIL_WIDTH = 180
EMPTY_SIGIL_HEIGHT = 84
EMPTY_CONTENT_PADDING = 64
SUGGESTION_COLUMN_WIDTH = 960


class AssistantEmptyState(QWidget):
    """A work-first start surface; suggestions fill the composer, never auto-send."""

    suggestion_picked = Signal(str)

    def __init__(self, parent=None, *, intents=None, pet_window=None,
                 config=None, clock=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-empty")
        self._config = config
        self._rows_key = None
        self.field = ImpressionField(self, clock=clock, variant="canvas")
        self.field.lower()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(theme.CONTENT_AXIS, 28, theme.CONTENT_AXIS, 28)
        outer.setSpacing(0)

        self._holder = QWidget(self)
        self._holder.setObjectName("assistant-empty-column")
        self._holder.setMaximumWidth(SUGGESTION_COLUMN_WIDTH)
        column = QVBoxLayout(self._holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)

        self._work_row = QHBoxLayout()
        self._work_row.setContentsMargins(0, 0, 0, 0)
        self._work_row.setSpacing(32)
        lead = QVBoxLayout()
        lead.setContentsMargins(0, 0, 0, 0)
        lead.setSpacing(8)
        self.sigil = ImpressionField(
            self._holder, clock=self.field.clock(), variant="sigil")
        self.sigil.setFixedSize(EMPTY_SIGIL_WIDTH, EMPTY_SIGIL_HEIGHT)
        lead.addWidget(self.sigil, 0, Qt.AlignmentFlag.AlignLeft)
        self.title = QLabel(self._holder)
        self.title.setObjectName("assistant-empty-title")
        self.title.setFont(theme.sans_font(theme.H1_PX, QFont.Weight.DemiBold))
        lead.addWidget(self.title)
        self.hint = QLabel(self._holder)
        self.hint.setObjectName("assistant-empty-hint")
        self.hint.setWordWrap(True)
        self.hint.setFont(theme.sans_font(15))
        lead.addWidget(self.hint)
        self._work_row.addLayout(lead, 3)

        self.suggestions = []
        self._suggestions_layout = QVBoxLayout()
        self._suggestions_layout.setContentsMargins(0, 12, 0, 0)
        self._suggestions_layout.setSpacing(6)
        self._work_row.addLayout(self._suggestions_layout, 2)
        column.addLayout(self._work_row)

        outer.addStretch(1)
        outer.addWidget(self._holder, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addStretch(1)
        self.apply_capabilities(config, intents=intents)

    def apply_capabilities(self, config=None, *, intents=None) -> None:
        from . import cards

        source = config if config is not None else self._config
        ready = bool(source is not None and cards.chat_ready(source))
        if intents is not None:
            rows = tuple(intents)
            hint = None
        elif source is not None:
            rows = cards.empty_intents(source)
            hint = cards.empty_hint(source)
        else:
            rows = ()
            hint = cards.EMPTY_HINT
        if hint is not None:
            self.hint.setText(hint)
            self.hint.setVisible(bool(hint) and not ready)
        key = tuple((row[0], row[1], row[2]) for row in rows)
        if key == self._rows_key:
            self._sync_width()
            return
        self._rows_key = key
        while self._suggestions_layout.count():
            item = self._suggestions_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.suggestions = []
        for title, detail, icon, *_rest in key:
            row = cards.SuggestionRow(title, detail, icon, self._holder)
            row.detail_label.hide()
            row.setToolTip(detail)
            if title == cards.EMPTY_INTENT_CONNECT_MODEL[0]:
                row.clicked.connect(lambda _checked=False: self._open_settings_page())
            else:
                row.clicked.connect(
                    lambda _checked=False, value=title: self.suggestion_picked.emit(value))
            self._suggestions_layout.addWidget(row)
            self.suggestions.append(row)
        self._sync_width()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.field.setGeometry(self.rect())
        self.field.lower()
        self._sync_width()

    def _sync_width(self) -> None:
        layout = self.layout()
        margins = layout.contentsMargins() if layout is not None else None
        available = self.width()
        if margins is not None:
            available -= margins.left() + margins.right()
        width = max(260, min(SUGGESTION_COLUMN_WIDTH, available))
        self._holder.setMinimumWidth(width if available >= 260 else 0)
        self._holder.setMaximumWidth(max(260, width))
        stacked = width < 760
        self._work_row.setDirection(
            QHBoxLayout.Direction.TopToBottom if stacked else QHBoxLayout.Direction.LeftToRight)
        text_width = max(
            QFontMetrics(self.title.font()).horizontalAdvance(self.title.text()),
            QFontMetrics(self.hint.font()).horizontalAdvance(self.hint.text()),
        )
        self._holder.setToolTip("" if text_width <= width else self.hint.text())
        suggestion_width = (width if stacked else max(
            260, (width - self._work_row.spacing()) * 2 // 5))
        for row in self.suggestions:
            row.set_compact(False)
            row.setMaximumWidth(suggestion_width)
            row.setFixedHeight(row.heightForWidth(suggestion_width))

    def _open_settings_page(self) -> None:
        from .cards import open_model_settings

        open_model_settings(self)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(260, 280)

    def suggestion_texts(self) -> list[str]:
        return [row.title() for row in self.suggestions]
