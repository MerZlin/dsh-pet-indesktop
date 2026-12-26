from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QStyle,
    QStyleOptionComboBox,
    QVBoxLayout,
    QWidget,
)

from ..settings_widgets import ToggleSwitch
from . import theme
from .chrome import Chevron, theme_tokens, token_colour, widget_config
from .theme import apply_tokens, stylesheet_values

CONTENT_WIDTH = 720
SHORT_WIDTH = 280
CARD_GAP = theme.SPACE_16


def stylesheet(config=None):
    """设置页那一份样式表，令牌取 `config` 所在配置根当前生效的那份。

    2026-11-26：令牌改走 `theme.stylesheet_values`（含用户覆盖层）。改前这里直接吃
    `TOKENS` 出厂表，于是 `theme.json` 只改得动对话页——同一屏被撕成两套配色，正是
    2026-11-25「全产品一套暖白」那条裁定要消灭的形态。

    不做无参结果缓存（F5）：缓存键里塞不进配置根与文件变化，调用方之间会串色。
    模板文件随包走，每次读取很便宜；令牌每次按调用方给的 config 现算。
    """
    template = Path(__file__).with_suffix(".qss").read_text(encoding="utf-8")
    return apply_tokens(template, stylesheet_values(config))


def column(parent, *, spacing=CARD_GAP, margins=(0, 0, 0, 0)):
    layout = QVBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def card(parent, title=None):
    frame = QFrame()
    frame.setObjectName("assistant-settings-card")
    frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    outer = column(frame, spacing=theme.SPACE_8,
                   margins=(20, theme.SPACE_16, 20, theme.SPACE_16))
    if title:
        heading = QLabel(title, frame)
        heading.setObjectName("assistant-settings-card-title")
        outer.addWidget(heading)
    content = QWidget(frame)
    layout = column(content, spacing=theme.SPACE_8)
    outer.addWidget(content)
    parent.addWidget(frame)
    return outer, layout


def short_control(control):
    control.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    control.setMaximumWidth(SHORT_WIDTH)
    return control


def field(layout, title, control, *, buddy=None, help_text=None):
    row = QWidget()
    field_layout = column(row, spacing=0)
    label = QLabel(title, row)
    label.setObjectName("assistant-settings-field-label")
    label.setWordWrap(True)
    label.setBuddy(buddy or control)
    target = buddy or control
    if not target.accessibleName():
        target.setAccessibleName(title)
    line = QHBoxLayout()
    line.setSpacing(theme.SPACE_8)
    line.addWidget(label, 1)
    line.addWidget(control, 3)
    field_layout.addLayout(line)
    if help_text:
        hint = QLabel(help_text, row)
        hint.setWordWrap(True)
        hint.setObjectName("assistant-settings-help")
        field_layout.addSpacing(theme.SPACE_4)
        field_layout.addWidget(hint)
        target.setAccessibleDescription(help_text)
    layout.addWidget(row)
    return row


def actions(layout, *buttons):
    row = QHBoxLayout()
    row.setSpacing(theme.SPACE_8)
    row.addStretch(1)
    for button in buttons:
        row.addWidget(button)
    layout.addLayout(row)
    return row


def _focus_ring_color(tokens=None) -> QColor:
    """焦点环：当前主色 + 低 alpha（`WATER` 的软环，不刺眼但一定看得见）。"""
    values = tokens if tokens is not None else theme.TOKENS
    colour = token_colour("PRIMARY", values)
    colour.setAlpha(31)
    return colour


class _FocusRing(QWidget):
    def __init__(self, target):
        super().__init__(target)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._target = target

    def paintEvent(self, event):  # noqa: N802
        if not self._target.hasFocus():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tokens = theme_tokens(widget_config(self._target))
        painter.setPen(QPen(_focus_ring_color(tokens), 3))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5), 4, 4)


class _FocusField:
    def __init__(self, parent=None):
        super().__init__(parent)
        self._ring = _FocusRing(self)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._ring.setGeometry(self.rect())
        self._ring.raise_()

    def focusInEvent(self, event):  # noqa: N802
        super().focusInEvent(event)
        self._ring.update()

    def focusOutEvent(self, event):  # noqa: N802
        super().focusOutEvent(event)
        self._ring.update()


class SettingsLineEdit(_FocusField, QLineEdit):
    pass


class SettingsSpinBox(_FocusField, QDoubleSpinBox):
    #: 步进（上下键 / 滚轮）走 `QAbstractSpinBox::stepBy`，Qt 没有为它发信号：步进之后文本
    #: 是按新值重写的，键入时留下的那串原文不再代表控件里的值，宿主因此需要一个"这一步不是
    #: 键入"的入口（`ToolTimingSettings._forget_typed_text`）。
    stepped = Signal()

    #: 显示时去掉多余的尾零：给"存的是秒、但用户看的是整数"的数字框用
    #: （`setDecimals(3)` 会把 10 秒显示成 "10.000 秒"）。与
    #: `settings_widgets.BrowserDoubleSpinBox.trim_whole_decimals` 是同一条判据——
    #: **精度不动**：小数位数仍由 `decimals()` 定，12.5 照样显示成 "12.5 秒"。
    trim_whole_decimals = False

    #: 越界的键入**不许被控件吞掉**。默认的 `QDoubleSpinBox` 会把超出上界的数字在键入时
    #: 直接扔掉（打 300 停在第 30 上），失焦时又把越界文本静默换回旧值——两种都把"用户到底
    #: 打了什么"抹平，于是页面上没有任何话可说（整台服务器被引擎判为不可用却零提示，正是
    #: 这样发生的）。置真时校验器对非法文本答 `Intermediate`：那一串留得住，由提交那一侧
    #: 说清为什么不要它。
    keeps_typed_text = False

    def stepBy(self, steps: int) -> None:  # noqa: N802 - Qt 的命名
        super().stepBy(steps)
        self.stepped.emit()

    def textFromValue(self, value: float) -> str:  # noqa: N802 - Qt 的命名
        text = super().textFromValue(value)
        if self.trim_whole_decimals and "." in text:
            text = text.rstrip("0").rstrip(".")
        return text

    def validate(self, text, pos):  # noqa: N802 - Qt 的命名
        state, text, pos = super().validate(text, pos)
        if self.keeps_typed_text and state == QValidator.State.Invalid:
            return QValidator.State.Intermediate, text, pos
        return state, text, pos


def settings_chevron(parent):
    # `color=None` 让 Chevron 每次绘制都从父链 config 读当前 INK_MUTED 令牌
    # （亮色下它与旧常量 INK_3 同值，暗色与热切换随主题走）。
    arrow = Chevron(12, parent, color=None, angle=90, stem=False)
    arrow.setFixedSize(10, 16)
    return arrow


class SettingsCombo(_FocusField, QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._chevron = settings_chevron(self)
        short_control(self)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        slot = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                           QStyle.SubControl.SC_ComboBoxArrow, self)
        self._chevron.move(slot.x() + (slot.width() - self._chevron.width()) // 2,
                           slot.y() + (slot.height() - self._chevron.height()) // 2)
        self._chevron.raise_()


def paint_switch(painter, checked, focused, *, y=2, tokens=None):
    """开关：开态主色实心，关态**看得见是"关"**（不是"禁用"）。

    2026-11-22（设计 §2）：关态的轨道改 `LINE_STRONG` 并给滑块一圈 `INK_4` 描边。改前轨道
    是 `theme.LINE`（#E9EDF3 on #FFFFFF ≈ 1.2:1），滑块又是纯白，整枚开关在白底上只剩
    一点影子——读起来与被禁用的控件是同一个意思。现在轨道与滑块各有一条读得出的边，
    禁用态则由调用方整体降到 0.55 透明度，两件事分开表达。

    焦点：软环之外再画一圈 1px 实色 `PRIMARY` 轮廓（对白 ≥7.5:1、对画布 ≥6.6:1），
    保证焦点指示不依赖低 alpha 洗色也达到 3:1。
    """
    values = tokens if tokens is not None else theme.TOKENS
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if focused:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_focus_ring_color(values))
        painter.drawRoundedRect(QRectF(0, y - 2, 36, 24), 12, 12)
        painter.setPen(QPen(token_colour("PRIMARY", values), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(0.5, y - 1.5, 35, 23), 11.5, 11.5)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(token_colour("PRIMARY" if checked else "LINE_STRONG", values))
    painter.drawRoundedRect(QRectF(0, y, 36, 20), 20 / 2, 20 / 2)
    knob = QRectF(18 if checked else 2, y + 2, 16, 16)
    painter.setBrush(token_colour("FIELD", values))
    painter.setPen(QPen(token_colour("FIELD" if checked else "INK_4", values), 1))
    painter.drawEllipse(knob.adjusted(0.5, 0.5, -0.5, -0.5))


class SettingsToggle(ToggleSwitch):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(36, theme.CONTROL_HEIGHT)

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        if not self.isEnabled():
            painter.setOpacity(0.55)
        paint_switch(painter, self.isChecked(), self.hasFocus(),
                     y=(self.height() - 20) // 2,
                     tokens=theme_tokens(widget_config(self)))


class SettingsCheck(QCheckBox):
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        if not self.isEnabled():
            painter.setOpacity(0.55)
        paint_switch(painter, self.isChecked(), self.hasFocus(),
                     y=(self.height() - 20) // 2,
                     tokens=theme_tokens(widget_config(self)))


class SaveNotice(QLabel):
    presence_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("assistant-settings-saved")
        self.setAccessibleName("保存状态")
        self.expiry = QTimer(self, singleShot=True, interval=1200)
        self.expiry.timeout.connect(self.clear)
        self.hide()

    def show_saved(self):
        self.setText("已保存")
        self.show()
        self.presence_changed.emit()
        self.expiry.start()

    def clear(self):
        self.expiry.stop()
        super().clear()
        self.hide()
        self.presence_changed.emit()

