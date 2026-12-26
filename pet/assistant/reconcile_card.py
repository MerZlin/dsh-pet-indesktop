# -*- coding: utf-8 -*-
"""「这几步的结果还没核对」那张卡（D4.5-A1）。

为什么要单独一张卡，而不是复用面板的「继续 / 重试」卡：那一类卡解决的是"这一轮没做成，
要不要再来一次"；这一张解决的是**"上一次到底有没有做成，只有你知道"**。两件事的按钮不
一样，语义更不能混：重试会再执行一次，核对只记录人看到的事实。

文案纪律（全部来自裁决原文，不在这里发明）：

1. 只说我方**真的**知道的：哪几件 operation 结果未知、属于哪个回合、工具与目标；
2. 确认动作只有三种回答，且都写成"用户自述"——`已提交` / `未执行` / `仍未知`。默认选
   `仍未知`（最保守的一档）：产品不替用户猜外部状态；
3. 必须写"你核对到了什么"才能提交：没有说明的确认等于没有核对；
4. 提交之后这张卡只显示**结果**：记录了什么、还剩几件、还有哪些事实仍然未知。它不会
   说"已验证"，因为用户的话不是产品的验证结论。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from . import theme
from .readonly_fact import WrappingFact

#: 三种回答的线上值与中文说法（顺序就是下拉框顺序，默认最后一项=最保守）。
RESOLVED_CHOICES = (
    ("committed", "已提交（我确认外部状态已是做完的样子）"),
    ("not_executed", "未执行（我确认外部状态没有变化）"),
    ("unknown", "仍未知（我承担确认，但外部状态确实判断不了）"),
)
DEFAULT_RESOLVED = "unknown"
#: 那张卡上"去看证据"的入口（唯一出处）。
OPEN_LOG_TEXT = "看这一轮记录"


def _item_label(item: dict) -> str:
    tool = str(item.get("toolName") or "工具")
    target = str(item.get("target") or "")
    operation = str(item.get("operationId") or "")
    text = tool + (f" · {target}" if target else "")
    turn = str(item.get("turnId") or "")
    return " · ".join(part for part in (text, operation, turn) if part)


class ReconcileCard(QFrame):
    """一张卡：列出待核对的 operation，收一条人的说明，记录他的核对。"""

    def __init__(self, parent, *, pending, on_reconcile, on_dismiss, title: str = "",
                 detail: str = "", on_open_log=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-reconcile")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._pending = tuple(dict(item) for item in pending)
        self._on_reconcile = on_reconcile
        self._submitted_note = ""
        self._on_dismiss = on_dismiss
        #: P2 附项 A-⑤：核对之前先能**看到**这一轮到底做了什么（任务记录里那几条）。
        #: 没有这个入口时，卡片只能让用户自己去"看真实产物"——而产品手上就有那份记录。
        self._on_open_log = on_open_log

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = WrappingFact(title or "请核对上次操作的结果", self)
        self.title_label.setObjectName("assistant-reconcile-title")
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.title_label)

        self.detail_label = WrappingFact(detail, self)
        self.detail_label.setVisible(bool(detail))
        self.detail_label.setObjectName("assistant-reconcile-detail")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.detail_label)

        #: 每一件待核对的操作一行：用户要能看见"到底是哪几件"。
        self.item_labels: list[QLabel] = []
        for index, item in enumerate(self._pending):
            prefix = "本次核对：" if index == 0 else "稍后核对："
            label = WrappingFact(prefix + _item_label(item), self)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setObjectName("assistant-reconcile-item")
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
            self.item_labels.append(label)

        self.guide = WrappingFact(
            "请先查看实际结果。这里只记录你的说明，不会重放操作，也不算机器核验。", self)
        layout.addWidget(self.guide)
        self.choice = QComboBox(self)
        self.choice.setAccessibleName("本次操作的核对结果")
        self.choice.setObjectName("assistant-reconcile-choice")
        for value, text in RESOLVED_CHOICES:
            self.choice.addItem(text, value)
        self.choice.setCurrentIndex(max(0, len(RESOLVED_CHOICES) - 1))
        self.choice.setToolTip(
            "你核对到的外部状态。产品只记录你的说法，不会替你验证，也不会因此重放这一步。")
        layout.addWidget(self.choice)

        self.note_label = WrappingFact("核对说明（必填）", self)
        layout.addWidget(self.note_label)
        self.note_edit = QLineEdit(self)
        self.note_label.setBuddy(self.note_edit)
        self.note_edit.setAccessibleName(self.note_label.text())
        self.note_edit.setAccessibleDescription(self.guide.text())
        self.note_edit.setObjectName("assistant-reconcile-note")
        self.note_edit.setPlaceholderText("你核对到了什么（例如：输出文件在，大小 1.2 KB）")
        self.note_edit.setToolTip("没有说明的确认等于没有核对，所以这里必须写点什么。")
        self.note_edit.textChanged.connect(self._refresh_actions)
        layout.addWidget(self.note_edit)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.confirm_button = QPushButton("记录我的核对", self)
        self.confirm_button.setObjectName("assistant-reconcile-confirm")
        #: 读屏口径与 `state_row.py` / `problem_notice.py` 同一份：按钮说得出**动作**。
        #: 只有 tooltip 是不够的——触摸板与触屏上它根本不会出现，而"写不进说明"的那一
        #: 刻恰恰是用户最需要知道"这枚键为什么点不动"的时候。名字取可见文字，不让读屏
        #: 念出与屏幕不一致的第二句话。
        self.confirm_button.setAccessibleName("记录我的核对")
        self.confirm_button.clicked.connect(self._confirm)
        #: 「看这一轮记录」：只跳任务记录（只读），**不**代替核对、也不改变任何结论。
        self.open_log_button = QPushButton(OPEN_LOG_TEXT, self)
        self.open_log_button.setObjectName("assistant-reconcile-open-log")
        self.open_log_button.setAccessibleName(OPEN_LOG_TEXT)
        self.open_log_button.clicked.connect(self._open_log)
        self.open_log_button.setVisible(callable(on_open_log))
        row.addWidget(self.open_log_button)
        self.dismiss_button = QPushButton("稍后再说", self)
        self.dismiss_button.setObjectName("assistant-reconcile-dismiss")
        self.dismiss_button.setAccessibleName("稍后再说")
        self.dismiss_button.clicked.connect(self._dismiss)
        row.addStretch(1)
        row.addWidget(self.dismiss_button)
        row.addWidget(self.confirm_button)
        self.setTabOrder(self.note_edit, self.open_log_button)
        self.setTabOrder(self.open_log_button, self.dismiss_button)
        self.setTabOrder(self.dismiss_button, self.confirm_button)
        layout.addLayout(row)
        self._refresh_actions()

    # ------------------------------------------------------------ 内部
    def _refresh_actions(self) -> None:
        has_note = bool(self.note_edit.text().strip())
        self.confirm_button.setEnabled(bool(self._pending) and has_note)
        hint = self.guide.text() if has_note else "请先写下你核对到了什么。"
        self.confirm_button.setToolTip(hint)
        self.confirm_button.setAccessibleDescription(hint)

    def _open_log(self) -> None:
        """跳任务记录（只读入口；核对本身仍然要用户自己写说明再提交）。"""
        if callable(self._on_open_log):
            self._on_open_log()

    def _confirm(self) -> None:
        note = self.note_edit.text().strip()
        if not note or not self._pending:
            return
        item = self._pending[0]
        state = str(self.choice.currentData() or DEFAULT_RESOLVED)
        reconcile = self._on_reconcile
        if callable(reconcile):
            self._submitted_note = note
            if reconcile(item, state, note) is False:
                self._submitted_note = ""

    def _dismiss(self) -> None:
        dismiss = self._on_dismiss
        if callable(dismiss):
            dismiss()

    # ------------------------------------------------------------ 结果
    def show_result(self, text: str) -> None:
        """把卡换成结果行：记了什么、还剩什么。动作行整体撤掉。"""
        self._pending = ()
        self.title_label.setText("核对已记录")
        self.detail_label.setText(str(text))
        self.detail_label.show()
        self.guide.hide()
        note = self._submitted_note
        self.note_label.setVisible(bool(note))
        self.note_label.setText(f"人工说明：{note}")
        for label in self.item_labels[1:]:
            label.hide()
        self.choice.setVisible(False)
        self.note_edit.setVisible(False)
        self.confirm_button.setVisible(False)
        self.dismiss_button.setText("知道了")
        self.dismiss_button.setAccessibleName(self.dismiss_button.text())
        self._refresh_actions()
