# -*- coding: utf-8 -*-
"""设置页的下拉/弹层表面：统一的 popover QSS、带勾选绘制的菜单、选择器与触发按钮。

浮层外观只有一份真源（``SETTINGS_POPUP_OBJECT_NAME`` + ``SETTINGS_POPUP_STYLESHEET``）：
``ModernSelect``、``SettingsMenuButton`` 与命令菜单共用它，深浅色只差
``_DARK_POPUP_OVERRIDE`` 这几行。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QColor, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QMenu, QPushButton, QWidget

from .primitives import _draw_chevron, _widget_dark, BROWSER_CONTROL_SPEC


SETTINGS_POPUP_OBJECT_NAME = "SettingsPopup"

SETTINGS_POPUP_STYLESHEET = """
QMenu#SettingsPopup {
    background: #ffffff;
    color: #202020;
    border: 1px solid #d8d8d8;
    border-radius: 10px;
    padding: 6px;
    font-size: 13px;
}
QMenu#SettingsPopup::item {
    min-height: 22px;
    padding: 4px 28px 4px 12px;
    border-radius: 7px;
}
QMenu#SettingsPopup::item:selected { background: #eeeeee; }
QMenu#SettingsPopup::indicator { width: 0; height: 0; }
"""

#: 深色档只覆盖浮层那三条规则；选择器名与 ``SETTINGS_POPUP_OBJECT_NAME`` 是同一个名字，
#: 所以这里直接写死，不再靠 ``.replace`` 占位符（占位符拼错时是静默空转）。
_DARK_POPUP_OVERRIDE = """
QMenu#SettingsPopup { background: #2a2a30; color: #e4e4e9; border: 1px solid #45454f; }
QMenu#SettingsPopup::item { color: #e4e4e9; }
QMenu#SettingsPopup::item:selected { background: #3a3a46; }
"""

def settings_popup_stylesheet(widget: QWidget | None = None) -> str:
    style = SETTINGS_POPUP_STYLESHEET
    if _widget_dark(widget):
        style += _DARK_POPUP_OVERRIDE
    return style

def configure_settings_action_popup(menu: QMenu) -> QMenu:
    """Apply the one shared settings popover surface to any menu."""
    menu.setObjectName(SETTINGS_POPUP_OBJECT_NAME)
    menu.setStyleSheet(settings_popup_stylesheet(menu))
    menu.setProperty("menuStyle", "modern")
    menu.setProperty("settingsPopup", True)
    return menu

class SettingsPopupAction(QAction):
    """Logical checked state painted by SettingsPopupMenu on the trailing edge."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self._settings_checkable = False
        self._settings_checked = False

    def setCheckable(self, checkable: bool) -> None:  # noqa: N802
        self._settings_checkable = bool(checkable)
        self.changed.emit()

    def isCheckable(self) -> bool:  # noqa: N802
        return self._settings_checkable

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        self._settings_checked = bool(checked)
        self.changed.emit()

    def isChecked(self) -> bool:  # noqa: N802
        return self._settings_checked

class SettingsPopupMenu(QMenu):
    """Shared menu surface for selectors and commands, including right checks."""

    def addAction(self, *args):  # noqa: N802
        if len(args) == 1 and isinstance(args[0], str):
            action = SettingsPopupAction(args[0], self)
            super().addAction(action)
            return action
        return super().addAction(*args)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(
            QColor("#a0a6b0" if _widget_dark(self) else "#454545"),
            1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
        ))
        for action in self.actions():
            if not action.isVisible() or not action.isCheckable() or not action.isChecked():
                continue
            rect = self.actionGeometry(action)
            x = rect.right() - 17.0
            y = rect.center().y()
            painter.drawLine(QPointF(x - 4, y), QPointF(x - 1, y + 3))
            painter.drawLine(QPointF(x - 1, y + 3), QPointF(x + 5, y - 5))

class SettingsMenuButton(QPushButton):
    """Command-menu trigger with the same anchor and chevron as ModernSelect."""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self._popup_menu: QMenu | None = None
        self.setProperty("settingsMenuButton", True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.clicked.connect(self.showPopup)

    def setPopupMenu(self, menu: QMenu) -> None:  # noqa: N802
        self._popup_menu = configure_settings_action_popup(menu)

    def popupMenu(self) -> QMenu | None:  # noqa: N802
        return self._popup_menu

    def showPopup(self) -> None:  # noqa: N802
        if self._popup_menu is None or not self.isEnabled():
            return
        self._popup_menu.setMinimumWidth(self.width())
        self._popup_menu.popup(self.mapToGlobal(QPoint(0, self.height() + 4)))

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        _draw_chevron(self, self.height() / 2.0, down=True)

class ModernSelect(QAbstractButton):
    """Custom-painted selector with a Modern-style popover, not a QComboBox."""

    currentIndexChanged = Signal(int)
    aboutToShowPopup = Signal()

    def __init__(self, parent=None, *, width: int = 132):
        super().__init__(parent)
        self._items: list[tuple[str, object]] = []
        self._index = -1
        self._hovered = False
        self._popup: QMenu | None = None
        # 置灰项（能力暂不可用，如非 Windows 的「桌面端界面」）：只影响弹窗里
        # 该项能否被点中。自绘文本区永远是当前值，调用方保证当前值不是置灰项。
        self._disabled: set[int] = set()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedHeight(BROWSER_CONTROL_SPEC["field_height"])
        self.setFixedWidth(width)
        self.clicked.connect(self.showPopup)

    def addItem(self, text: str, data=None) -> None:  # noqa: N802
        self._items.append((str(text), data))
        if self._index < 0:
            self.setCurrentIndex(0)

    def count(self) -> int:
        return len(self._items)

    def clear(self) -> None:
        self._items.clear()
        self._disabled.clear()
        self._index = -1
        self.setText("")
        self.update()

    def setItemDisabled(self, index: int, disabled: bool = True) -> None:  # noqa: N802
        """置灰单项：弹窗里点不动（平台能力暂不可用，见 docs/SETTINGS-CHANGE-GATES.md §4）。"""
        if not 0 <= index < len(self._items):
            return
        if disabled:
            self._disabled.add(index)
        else:
            self._disabled.discard(index)

    def isItemDisabled(self, index: int) -> bool:  # noqa: N802
        return index in self._disabled

    def itemData(self, index: int):  # noqa: N802
        return self._items[index][1] if 0 <= index < len(self._items) else None

    def itemText(self, index: int) -> str:  # noqa: N802
        return self._items[index][0] if 0 <= index < len(self._items) else ""

    def setItemData(self, index: int, value, role=None) -> None:  # noqa: N802
        # Foreground roles are unnecessary because the custom popup owns its
        # palette; other calls update the stored data payload.
        if role is None and 0 <= index < len(self._items):
            text, _old = self._items[index]
            self._items[index] = (text, value)

    def findData(self, data) -> int:  # noqa: N802
        for index, (_, item_data) in enumerate(self._items):
            if item_data == data:
                return index
        return -1

    def setCurrentData(self, data) -> None:  # noqa: N802
        index = self.findData(data)
        if index >= 0:
            self.setCurrentIndex(index)

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if not 0 <= index < len(self._items) or index == self._index:
            return
        self._index = index
        self.setText(self._items[index][0])
        self.currentIndexChanged.emit(index)
        self.update()

    def currentIndex(self) -> int:  # noqa: N802
        return self._index

    def currentData(self):  # noqa: N802
        return self._items[self._index][1] if 0 <= self._index < len(self._items) else None

    def currentText(self) -> str:  # noqa: N802
        return self._items[self._index][0] if 0 <= self._index < len(self._items) else ""

    def suggestedWidth(self) -> int:  # noqa: N802
        """装得下最长项文案所需的控件宽度。

        自绘文本区不带省略号（``paintEvent`` 直接 ``drawText`` 到
        ``width() - 34``：左内缩 10 + 右侧 24 留给 chevron），宽度不够就**裁字**。
        调用方加长下拉文案时用本方法取宽度，别再手算固定值。"""
        widest = max(
            (self.fontMetrics().horizontalAdvance(text) for text, _ in self._items),
            default=0,
        )
        return widest + 34

    def popupStyleSheet(self) -> str:  # noqa: N802
        return settings_popup_stylesheet(self)

    def showPopup(self) -> None:  # noqa: N802
        self.aboutToShowPopup.emit()
        popup = self._popup
        if popup is None:
            popup = configure_settings_action_popup(SettingsPopupMenu(self))
            self._popup = popup
        else:
            # Reuse one native popup instead of retaining a new child QMenu on
            # every open. Deleting on close is unsafe here because Qt performs
            # that deletion asynchronously while Python still owns the wrapper.
            popup.clear()
        popup.setMinimumWidth(self.width())
        for index, (text, _) in enumerate(self._items):
            action = popup.addAction(text)
            action.setCheckable(True)
            action.setChecked(index == self._index)
            action.setEnabled(index not in self._disabled)
            action.triggered.connect(
                lambda _checked=False, index=index: self.setCurrentIndex(index)
            )
        popup.popup(self.mapToGlobal(QPoint(0, self.height() + 4)))

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        dark = _widget_dark(self)
        bg, border_idle, fg = ("#2e2e35", "#4a4a54", "#e4e4e9") if dark else ("#ffffff", "#cfd4da", "#202124")
        hover_border = "#56565f" if dark else "#aeb6c0"
        border = "#0a84ff" if self.hasFocus() else (hover_border if self._hovered else border_idle)
        painter.setBrush(QColor(bg))
        painter.setPen(QPen(QColor(border), 1.5 if self.hasFocus() else 1.0))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 8, 8)
        painter.setPen(QColor(fg))
        painter.drawText(QRectF(10, 0, self.width() - 34, self.height()), Qt.AlignmentFlag.AlignVCenter, self.currentText())
        painter.end()
        _draw_chevron(self, self.height() / 2.0, down=True)
