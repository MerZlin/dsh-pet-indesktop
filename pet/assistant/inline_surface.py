# -*- coding: utf-8 -*-
"""**页内完成**的两种面：确认条与展开表单。

用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。** 所以「危险动作先问一句」「填一份表单」这两件事都不再有窗口，而是页面里
一块**可展开/可收起**的区域：

* `InlineConfirmStrip` —— 页内确认条（形态照 `ai_settings.py::_ask_delete_model` 那一行，
  那里已经写明"危险动作的第一步是页内确认条，不是新窗口、不是 QMessageBox"）；
* `InlineForm` —— 页内展开的表单（保存失败**不收起**，原因写在 `problem_label` 上）。

## 为什么单独成模块

1. `agent_pages.py` 顶层**不碰 Qt**（它 `import` 完之后连 `PySide6` 都不加载，这是那一页
   能被无窗口进程 import 的前提，`tests/test_assistant_no_modal_surfaces.py` 钉着）；
   而 Esc/Enter 的语义必须落在**真的能收到键盘事件的控件**上，不能是组合出来的空壳。
2. 键盘语义、失败可见、同一时刻只开一个——这三条在两页与输入区之间是同一份口径，
   写两遍就是两套会分叉的语义。

## 键盘语义（本批验收 ①）

| 键 | 确认条 | 展开表单 |
|---|---|---|
| `Esc` | 取消这次确认（收起，什么都不动） | 取消这次输入（收起，一个字节都不写） |
| `Enter` | **不做**（默认方向永远是"不做"：直接回车不会删任何东西） | 提交（多行文本框里的回车仍是换行） |

`Esc` 只吃掉**这一次页内输入**：事件在这里被 accept，不会冒泡到外层窗口，所以它不会
关掉整个「肥鱼助手」页，更不会关窗。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import theme

#: 确认条 / 表单的对象名（样式与测试都按它找控件，不靠私有属性）。
CONFIRM_STRIP_NAME = "assistant-inline-confirm"
FORM_NAME = "assistant-inline-form"

#: 这一族动作按钮的高度：28px（`theme.CONTROL_HEIGHT`，与决策键同一把尺）。
DECISION_BUTTON_HEIGHT = theme.CONTROL_HEIGHT


class InlineSurface(QWidget):
    """页内面的公共底座：`Esc` 取消、`Enter` 落到**最安全的那一边**。

    收起/展开的状态由 `_open` 记住，而不是问 Qt 的 `isVisible()`：页面没显示的时候
    `isVisible()` 对每一块都返回 False，那会让"表单现在开着吗"这个问题永远答"没开"。
    """

    #: 用户放弃了这次页内输入（Esc / 取消键 / 确认条的"直接回车"）。
    cancelled = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._open = False
        self.hide()

    # ---------------------------------------------------------------- 状态
    def is_open(self) -> bool:
        return self._open

    def open_surface(self) -> None:
        self._open = True
        self.setVisible(True)

    def dismiss(self) -> None:
        """收起（不发声：程序回显不是用户动作）。"""
        self._open = False
        self.setVisible(False)

    def cancel(self) -> None:
        """用户放弃这次输入：收起并说一声（订阅方据此把自己那边的状态复原）。"""
        self.dismiss()
        self.cancelled.emit()

    # ---------------------------------------------------------------- 键盘
    def on_return(self) -> None:  # pragma: no cover - 子类必须给出一边
        """直接回车落到哪一边。默认是**不做**：宁可少做一次，不可多做一次。"""
        self.cancel()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 的钩子名
        key = event.key()
        if key == Qt.Key.Key_Escape:
            event.accept()
            self.cancel()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.on_return()
            return
        super().keyPressEvent(event)


class InlineFocusReveal(QObject):
    """活动与决策共用。键盘移入或坞缩小时，只滚动当前控件所在的内层视口。"""

    def __init__(self, dock, scroll=None):
        super().__init__(dock)
        QApplication.instance().focusChanged.connect(self._reveal)
        if scroll is not None:
            # 换行重排会改动滚动范围，Qt 随后才把旧值夹回新范围。
            scroll.verticalScrollBar().rangeChanged.connect(
                self._reveal, Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _reveal(self):
        current = QApplication.focusWidget()
        dock = self.parent()
        if current is None or not dock.isAncestorOf(current):
            return
        ancestor = current.parentWidget()
        while ancestor is not None and ancestor is not dock:
            if isinstance(ancestor, QScrollArea):
                ancestor.ensureWidgetVisible(current, 0, 0)
                break
            ancestor = ancestor.parentWidget()


def restore_focus(window, target) -> bool:
    """页面和页内确认共用。异步换页后原控件可能已经销毁或不再可见。"""
    from shiboken6 import isValid

    if (target is None or not isValid(target) or target.window() is not window
            or not target.isVisible() or not target.isEnabled()):
        return False
    target.setFocus(Qt.FocusReason.OtherFocusReason)
    return True


class InlineConfirmStrip(InlineSurface):
    """页内确认条：一句正文 + 「确认」/「取消」。

    三条硬口径：
    * 正文承担**全部解释义务**（点名目标 + 说清不可撤销 + 说清下一步是谁写盘）；
    * `取消` 拿焦点，`Enter` 与 `Esc` 都落到"不做"——默认方向不能是"继续"；
    * 确认键**不是**默认按钮（`setAutoDefault(False)`），键盘误触 Enter 不会触发它。
    """

    confirmed = Signal()

    def __init__(self, parent=None, *, confirm_text: str = "确认") -> None:
        super().__init__(parent)
        self._return_focus = None
        self.setObjectName(CONFIRM_STRIP_NAME)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACE_8)
        self.text_label = QLabel("", self)
        self.text_label.setObjectName(f"{CONFIRM_STRIP_NAME}-text")
        self.text_label.setTextFormat(Qt.TextFormat.PlainText)
        self.text_label.setWordWrap(True)
        # 一段没有空格的正文（一条长 URL、一个长 serverId）在 `wordWrap` 下仍然报到
        # `minimumSizeHint`，于是页面被撑到两千多像素——横向滚动条就是这么来的。
        # 横向策略取 `Ignored`：正文永远按**页面给的宽度**折行，不反过来决定页面多宽。
        self.text_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.text_label)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(theme.SPACE_8)
        self.confirm_button = QPushButton(confirm_text, self)
        self.confirm_button.setObjectName(f"{CONFIRM_STRIP_NAME}-yes")
        self.confirm_button.setProperty("decisionAction", True)
        self.confirm_button.setProperty("primary", True)
        self.confirm_button.setFixedHeight(DECISION_BUTTON_HEIGHT)
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.confirm_button.clicked.connect(self.confirm)
        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.setObjectName(f"{CONFIRM_STRIP_NAME}-cancel")
        self.cancel_button.setProperty("decisionAction", True)
        self.cancel_button.setFixedHeight(DECISION_BUTTON_HEIGHT)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setDefault(False)
        self.cancel_button.setToolTip("Esc 也是取消：这一步什么都不会做")
        self.cancel_button.clicked.connect(self.cancel)
        # 右端次序 = [次动作(取消)][主动作(确认)]：安全侧永远在左边，主操作贴右端。
        # 次序变了，但**默认方向没变**——焦点与 Enter 仍在「取消」上（见 `ask` /
        # `on_return`）：主在右不等于回车就执行。
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.confirm_button)
        layout.addLayout(buttons)

    # ---------------------------------------------------------------- 动作
    def ask(self, text: str, confirm_text: str | None = None, *,
            width: int | None = None) -> None:
        """摆出这一条确认：正文写全，焦点落在「取消」上。

        `width` 只给"弹层里的确认"用（那一块没有外部布局给宽度，得自己定一个折行宽）；
        页面里的确认条**不给**宽：它跟着页面走。
        """
        self.text_label.setText(str(text or ""))
        if width is not None:
            self.text_label.setFixedWidth(int(width))
        if confirm_text is not None:
            self.confirm_button.setText(str(confirm_text))
        if not self.is_open():
            self._return_focus = self.window().focusWidget()
        self.open_surface()
        # 焦点在「取消」上：键盘用户第一步就能按回车/Esc 退出，不必先看清两颗按钮。
        self.cancel_button.setFocus()

    def dismiss(self) -> None:
        self._return_focus = None
        super().dismiss()

    def cancel(self) -> None:
        target = self._return_focus
        self.dismiss()
        restore_focus(self.window(), target)
        self.cancelled.emit()

    def confirm(self) -> None:
        self.dismiss()
        self.confirmed.emit()

    def on_return(self) -> None:
        """确认条上的直接回车 = 不做（默认方向永远是更安全的那一边）。"""
        self.cancel()


class InlineForm(InlineSurface):
    """页内展开的表单外壳：字段区 + 说明/问题行 + 保存/取消。

    字段由调用方塞进来（`add_row` / `add_widget`）——这一族不认识任何业务字段，
    所以 MCP 页的 serverId/命令/网址与以后别的表单共用同一套键盘与失败口径。
    """

    #: 用户按了「保存」（或字段里直接回车）。
    save_requested = Signal()

    def __init__(self, parent=None, *, title: str = "", save_text: str = "保存") -> None:
        super().__init__(parent)
        self.setObjectName(FORM_NAME)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.SPACE_12)
        self.title_label = QLabel(str(title or ""), self)
        self.title_label.setObjectName(f"{FORM_NAME}-title")
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setVisible(bool(title))
        layout.addWidget(self.title_label)

        self.rows_holder = QWidget(self)
        self.rows = QFormLayout(self.rows_holder)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.addWidget(self.rows_holder)

        self.body_holder = QWidget(self)
        self.body = QVBoxLayout(self.body_holder)
        self.body.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.body_holder)

        self.problem_label = QLabel("", self)
        self.problem_label.setObjectName(f"{FORM_NAME}-problem")
        self.problem_label.setTextFormat(Qt.TextFormat.PlainText)
        self.problem_label.setWordWrap(True)
        # 原因里常带路径 / serverId（没有空格可断），同 `text_label` 那条理由。
        self.problem_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.problem_label)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(theme.SPACE_8)
        self.save_button = QPushButton(save_text, self)
        self.save_button.setObjectName(f"{FORM_NAME}-save")
        self.save_button.setProperty("decisionAction", True)
        self.save_button.setProperty("primary", True)
        self.save_button.setFixedHeight(DECISION_BUTTON_HEIGHT)
        self.save_button.setAutoDefault(False)
        self.save_button.setDefault(False)
        self.save_button.clicked.connect(self.request_save)
        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.setObjectName(f"{FORM_NAME}-cancel")
        self.cancel_button.setProperty("decisionAction", True)
        self.cancel_button.setFixedHeight(DECISION_BUTTON_HEIGHT)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setDefault(False)
        self.cancel_button.setToolTip("Esc 也是取消：这次填的内容一个字节都不写")
        self.cancel_button.clicked.connect(self.cancel)
        # 右端次序 = [次动作(取消)][主动作(保存)]：与确认条同一套几何。
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

    # ---------------------------------------------------------------- 形状
    def add_row(self, label: str, widget) -> None:
        self.rows.addRow(str(label), widget)

    def add_widget(self, widget, stretch: int = 0) -> None:
        self.body.addWidget(widget, stretch)

    # ---------------------------------------------------------------- 状态
    def problem(self) -> str:
        """此刻挂在这一面上的原因（空串 = 没有）。"""
        return self.problem_label.text()

    def say_problem(self, text: str) -> None:
        """写一条原因：**面不收起**（失败要看得见，不许静默关掉）。"""
        self.problem_label.setText(str(text or ""))

    def open_surface(self) -> None:
        self.problem_label.setText("")
        super().open_surface()

    def request_save(self) -> None:
        self.save_requested.emit()

    def on_return(self) -> None:
        """字段里直接回车 = 提交（多行文本框自己会吃掉回车，所以那里仍是换行）。"""
        self.request_save()
