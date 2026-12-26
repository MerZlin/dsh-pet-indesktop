# -*- coding: utf-8 -*-
"""Responsive model settings workspace: current, discovery, verification, advanced."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLayout, QVBoxLayout, QWidget

from . import theme


class ModelWorkspace(QWidget):
    """Own the geometry of model discovery, key checks and provider details."""

    def __init__(self, overview: QWidget, models: QWidget, keys: QWidget,
                 connection: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.overview = overview
        self.models = models
        self.keys = keys
        self.connection = connection
        self._first_entry = False
        self._arrangement = None
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(theme.SETTINGS_GROUP_GAP)
        root.addWidget(overview)
        self.split = QHBoxLayout()
        self.split.setSpacing(theme.SETTINGS_GROUP_GAP)
        root.addLayout(self.split)
        root.addWidget(connection)

    def set_first_entry(self, first_entry: bool) -> None:
        self._first_entry = bool(first_entry)
        self.sync_density()

    def sync_density(self) -> None:
        vertical = self._first_entry or (self.width() > 0 and self.width() < 600)
        order = ((self.keys, self.models) if self._first_entry
                 else (self.models, self.keys))
        signature = (vertical, tuple(order))
        if self._arrangement == signature:
            return
        self._arrangement = signature
        self.split.setDirection(
            QHBoxLayout.Direction.TopToBottom if vertical
            else QHBoxLayout.Direction.LeftToRight)
        while self.split.count():
            self.split.takeAt(0)
        for index, widget in enumerate(order):
            self.split.addWidget(widget, 3 if index == 0 else 2, Qt.AlignmentFlag.AlignTop)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.sync_density()
