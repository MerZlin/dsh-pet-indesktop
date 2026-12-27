from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QDialog, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QPushButton, QVBoxLayout


class DeleteConversationDialog(QDialog):
    def __init__(self, count: int = 1, parent=None, *, window_title: str | None = None,
                 title_text: str | None = None, detail_text: str | None = None,
                 confirm_text: str | None = None):
        super().__init__(parent)
        self.setObjectName("delete-conversation-dialog")
        self.setWindowTitle("删除对话" if window_title is None else window_title)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(True)
        self.setFixedWidth(430)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 20)
        self.card = QFrame(self)
        self.card.setObjectName("delete-dialog-card")
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(26, 24, 26, 22)
        card_layout.setSpacing(12)
        subject = "该对话" if count == 1 else f"选中的 {count} 个对话"
        title = QLabel(
            f"删除后，{subject}将不可恢复" if title_text is None else title_text, self.card
        )
        title.setObjectName("delete-dialog-title")
        detail = QLabel(
            "由这些对话生成的分享链接也将失效" if detail_text is None else detail_text,
            self.card,
        )
        detail.setObjectName("delete-dialog-detail")
        card_layout.addWidget(title)
        card_layout.addWidget(detail)
        card_layout.addSpacing(10)

        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton("取消", self.card)
        cancel.setObjectName("cancel-delete-button")
        confirm = QPushButton(
            ("删除该对话" if count == 1 else f"删除 {count} 个对话")
            if confirm_text is None else confirm_text, self.card
        )
        confirm.setObjectName("confirm-delete-button")
        confirm.setDefault(True)
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self.accept)
        actions.addWidget(cancel)
        actions.addWidget(confirm)
        card_layout.addLayout(actions)
        layout.addWidget(self.card)

        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 7)
        shadow.setColor(QColor(24, 29, 38, 65))
        self.card.setGraphicsEffect(shadow)

        self.setStyleSheet(
            "QDialog#delete-conversation-dialog{background:transparent;color:#181b20;}"
            "QFrame#delete-dialog-card{background:#fff;border:1px solid #e2e5ea;"
            "border-radius:18px;}"
            "QLabel#delete-dialog-title{font-size:16px;font-weight:650;}"
            "QLabel#delete-dialog-detail{font-size:13px;color:#505660;}"
            "QPushButton{min-width:92px;min-height:38px;padding:0 16px;border-radius:19px;"
            "border:1px solid #dfe2e7;background:#fff;font-size:13px;}"
            "QPushButton:hover{background:#f5f6f8;}"
            "QPushButton#confirm-delete-button{border:none;background:#ef2727;color:#fff;font-weight:600;}"
            "QPushButton#confirm-delete-button:hover{background:#d91f1f;}"
        )


def confirm_dialog(count: int, parent, **wording) -> bool:
    dialog = DeleteConversationDialog(count, parent, **wording)
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    # The hidden top-level dialog otherwise remains owned by the window.
    dialog.deleteLater()
    return accepted
