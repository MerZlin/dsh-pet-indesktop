# -*- coding: utf-8 -*-
"""Assistant turn identity and the current work summary."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QWidget

from . import theme
from .readonly_fact import ElidedFact


class TurnHeader(QWidget):
    """One stable line of identity plus progressive work context."""

    def __init__(self, avatar: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-turn-header")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.MESSAGE_AVATAR_GAP)
        layout.addWidget(avatar, 0, Qt.AlignmentFlag.AlignVCenter)
        self.role_label = QLabel("肥鱼", self)
        self.role_label.setObjectName("assistant-turn-role")
        self.role_label.setFont(theme.sans_font(15, QFont.Weight.DemiBold))
        layout.addWidget(self.role_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.activity_label = ElidedFact(parent=self)
        self.activity_label.setObjectName("assistant-turn-activity")
        self.activity_label.setFont(theme.sans_font(theme.AUX_PX))
        self.activity_label.setVisible(False)
        layout.addWidget(self.activity_label, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
        self._stacked = False

    def set_stacked(self, stacked: bool) -> None:
        self._stacked = bool(stacked)
        layout = self.layout()
        layout.setDirection(
            QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight)
        layout.setSpacing(theme.SPACE_8 if stacked else theme.MESSAGE_AVATAR_GAP)
        self.activity_label.setVisible(bool(self.activity_label.text()) and not self._stacked)

    def set_activity(self, text: str) -> None:
        value = " ".join(str(text or "").split())
        self.activity_label.setText(value)
        self.activity_label.setToolTip(value)
        self.activity_label.setAccessibleDescription(value)
        self.activity_label.setVisible(bool(value) and not self._stacked)
