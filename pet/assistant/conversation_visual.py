# -*- coding: utf-8 -*-
"""Conversation composition: responsive turn anchor and factual delivery closure."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QPushButton, QVBoxLayout, QWidget

from . import motion, theme
from .status_glyph import STATE_DONE, StatusGlyph


class DeliveryLedger(QWidget):
    """A closing ledger backed only by artifacts already present on tool rows."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-delivery-ledger")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._entries = []
        self._opener = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 12, 0, 12)
        layout.setSpacing(12)
        self.glyph = StatusGlyph(STATE_DONE, self)
        layout.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignTop)
        self.kicker_label = QLabel("交付结果", self)
        self.kicker_label.setObjectName("assistant-delivery-kicker")
        layout.addWidget(self.kicker_label, 0, Qt.AlignmentFlag.AlignTop)
        text_host = QWidget(self)
        text_layout = QVBoxLayout(text_host)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(4)
        self.artifact_label = QLabel(text_host)
        self.artifact_label.setObjectName("assistant-delivery-artifact")
        self.artifact_label.setWordWrap(True)
        self.artifact_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text_layout.addWidget(self.artifact_label)
        self.fact_label = QLabel(text_host)
        self.fact_label.setObjectName("assistant-delivery-fact")
        self.fact_label.setWordWrap(True)
        text_layout.addWidget(self.fact_label)
        layout.addWidget(text_host, 1)
        self.open_button = QPushButton("打开文件", self)
        self.open_button.setObjectName("assistant-delivery-open")
        self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_button.setAutoDefault(False)
        self.open_button.clicked.connect(self._open_current)
        layout.addWidget(self.open_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hide()

    def set_entries(self, entries, opener) -> None:
        appearing = bool(entries) and self.isHidden()
        self._entries = list(entries)
        self._opener = opener
        self.setVisible(bool(self._entries))
        if appearing:
            motion.fade_in(self)
        if not self._entries:
            self.open_button.setMenu(None)
            return
        facts = [fact for _key, fact in self._entries]
        first = facts[0]
        self.artifact_label.setText(first.name + (f" 等 {len(facts)} 份文件" if len(facts) > 1 else ""))
        self.artifact_label.setToolTip("\n".join(fact.path for fact in facts))
        self.artifact_label.setAccessibleName(self.artifact_label.text())
        facts_text = []
        if first.source_label:
            facts_text.append(first.source_label)
        if first.bytes:
            facts_text.append(f"{first.bytes:,} 字节")
        facts_text.append(f"{len(facts)} 份交付物")
        self.fact_label.setText(" · ".join(facts_text))
        self.open_button.setText("打开文件" if len(facts) == 1 else "选择文件")
        self.open_button.setAccessibleName(
            f"打开 {first.name}" if len(facts) == 1 else f"选择要打开的 {len(facts)} 份交付物")
        self.open_button.setMenu(None)
        if len(facts) > 1:
            menu = QMenu(self.open_button)
            menu.setObjectName("assistant-delivery-menu")
            for key, fact in self._entries:
                action = menu.addAction(fact.line())
                action.setToolTip(fact.path)
                action.triggered.connect(
                    lambda _checked=False, card_key=key, path=fact.path: self._open(card_key, path))
            self.open_button.setMenu(menu)

    def _open_current(self) -> None:
        if len(self._entries) == 1:
            key, fact = self._entries[0]
            self._open(key, fact.path)

    def _open(self, key, path) -> None:
        if callable(self._opener):
            self._opener(key, path)


def sync_delivery(bubble) -> None:
    if bubble.delivery is None or bubble.steps is None:
        return
    entries = []
    seen = set()
    for card in bubble.steps.tool_cards():
        key = (card.get("turn_id"), card.get("operation_id"))
        for fact in card.get("artifacts") or ():
            if not fact.path or fact.path in seen:
                continue
            seen.add(fact.path)
            entries.append((key, fact))
    bubble.delivery.set_entries(entries, bubble.steps.open_artifact)


def make_turn_anchor(bubble) -> QWidget:
    anchor = QWidget(bubble)
    anchor.setObjectName("assistant-turn-anchor")
    anchor.setFixedWidth(theme.TURN_ANCHOR_WIDTH)
    layout = QVBoxLayout(anchor)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    anchor.hide()
    return anchor


def sync_turn_composition(bubble, available: int) -> None:
    if bubble.turn_anchor is None or bubble.turn_header is None:
        return
    wide = int(available) >= theme.TURN_ANCHOR_MIN_WIDTH
    header = bubble.turn_header
    if wide:
        if header.parentWidget() is not bubble.turn_anchor:
            bubble._layout.removeWidget(header)
            header.setParent(bubble.turn_anchor)
            bubble.turn_anchor.layout().addWidget(header)
        header.set_stacked(True)
        bubble.turn_anchor.show()
    else:
        if header.parentWidget() is not bubble.surface:
            bubble.turn_anchor.layout().removeWidget(header)
            header.setParent(bubble.surface)
            bubble._layout.insertWidget(0, header)
        header.set_stacked(False)
        bubble.turn_anchor.hide()


def turn_anchor_allowance(bubble) -> int:
    if bubble.turn_anchor is None or bubble.turn_anchor.isHidden():
        return 0
    return theme.TURN_ANCHOR_WIDTH + theme.TURN_ANCHOR_GAP
