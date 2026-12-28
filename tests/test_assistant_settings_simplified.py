from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel, QLineEdit, QTableWidget, QWidget

from pet.assistant.settings_host import CATEGORY_MODELS
from pet.config import Config
from tests.test_assistant_ai_window_entry import FakeConnection
from tests.test_assistant_panel import _FakeService, _pump_deferred, app

import pytest


def _visible_text(root):
    for widget in root.findChildren(QWidget):
        if not widget.isVisible():
            continue
        if isinstance(widget, (QAbstractButton, QLabel)):
            yield widget.text()
        if isinstance(widget, QLineEdit):
            yield widget.displayText() or widget.placeholderText()
        if isinstance(widget, QComboBox):
            yield from (widget.itemText(i) for i in range(widget.count()))
        if isinstance(widget, QTableWidget):
            for column in range(widget.columnCount()):
                if widget.isColumnHidden(column):
                    continue
                yield widget.horizontalHeaderItem(column).text()
                for row in range(widget.rowCount()):
                    item = widget.item(row, column)
                    if item is not None and not widget.isRowHidden(row):
                        yield item.text()
