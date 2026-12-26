# -*- coding: utf-8 -*-
"""On-demand conversation search and history, outside the primary reading flow."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from . import motion, theme
from .chrome import GROUP_ROLE


class SessionLibrary(QFrame):
    """A lightweight session surface that appears only when the user asks for it."""

    dismissed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-session-library")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QHBoxLayout()
        title = QLabel("会话", self)
        title.setObjectName("assistant-session-library-title")
        title.setFont(theme.sans_font(18, QFont.Weight.Medium))
        heading.addWidget(title)
        heading.addStretch(1)
        self.close_button = QPushButton("收起", self)
        self.close_button.setObjectName("assistant-session-library-close")
        self.close_button.setAutoDefault(False)
        self.close_button.setAccessibleName("收起会话")
        self.close_button.clicked.connect(self.dismiss)
        heading.addWidget(self.close_button)
        root.addLayout(heading)
        self.content_layout = root
        self.session_search = None
        self.session_list = None
        self.fulltext_results = None
        self._return_focus = None
        self.hide()

    def adopt(self, *, search, recent, sessions) -> None:
        self.session_search = search
        self.session_list = sessions
        self.content_layout.addWidget(search)
        self.content_layout.addWidget(recent)
        self.content_layout.addWidget(sessions, 1)
        sessions.itemClicked.connect(self._select)
        sessions.itemActivated.connect(self._select)

    def attach_results(self, widget: QWidget) -> None:
        index = self.content_layout.indexOf(self.session_list)
        self.content_layout.insertWidget(index + 1, widget, 1)
        self.fulltext_results = widget

    def open(self) -> None:
        self._return_focus = self.window().focusWidget()
        self.show()
        self.raise_()
        motion.fade_in(self)
        if self.session_search is not None:
            self.session_search.setFocus(Qt.FocusReason.OtherFocusReason)

    def dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()
        if self._return_focus is not None:
            self._return_focus.setFocus(Qt.FocusReason.OtherFocusReason)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            event.accept()
            return
        super().keyPressEvent(event)

    def _select(self, item, _previous=None) -> None:
        if item is not None and not item.data(GROUP_ROLE):
            self.dismiss()
