# -*- coding: utf-8 -*-
"""Current-model summary for the model settings main path."""

from __future__ import annotations

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from . import theme
from .impression import ImpressionField


class CurrentModelSummary(QFrame):
    """Project the existing active-model widgets and connection facts."""

    def __init__(self, active_title: QLabel, active_label: QWidget,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ai-settings-current-model")
        clock = getattr(self.window(), "thought_clock", None)
        self.field = ImpressionField(self, clock=clock, variant="banner")
        self.field.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 16, 0, 16)
        layout.setSpacing(4)
        self.caption = QLabel("当前模型", self)
        self.caption.setObjectName("ai-settings-current-caption")
        layout.addWidget(self.caption)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.model_name = active_label
        self.model_name.setObjectName("ai-settings-current-name")
        self.model_name.setFont(theme.sans_font(25, QFont.Weight.DemiBold))
        row.addWidget(self.model_name, 1)
        self.in_use_badge = active_title
        self.in_use_badge.setParent(self)
        self.in_use_badge.hide()
        self.switch_button = QPushButton("切换模型", self)
        self.switch_button.setObjectName("ai-settings-switch-model")
        self.switch_button.setAutoDefault(False)
        self.switch_button.setAccessibleName("切换模型")
        row.addWidget(self.switch_button, 0)
        layout.addLayout(row)

        self.connection_label = QLabel(self)
        self.connection_label.setObjectName("ai-settings-current-connection")
        self.connection_label.setWordWrap(True)
        layout.addWidget(self.connection_label)
        self.status_label = QLabel(self)
        self.status_label.setObjectName("ai-settings-current-status")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        clock = getattr(self.window(), "thought_clock", None)
        if clock is not None:
            self.field.set_clock(clock)
        super().showEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.field.setGeometry(self.rect())
        self.field.lower()

    def sync_connection(self, title: str, key_fact: str, *, has_model: bool) -> None:
        self.connection_label.setText(f"当前连接：{title}" if title else "先接入一家服务商")
        self.status_label.setText("" if has_model else "请选择模型")
        self.status_label.setVisible(not has_model)
        self.connection_label.setToolTip(f"密钥：{key_fact}。切换模型后，下一轮对话使用。")
        self.switch_button.setEnabled(has_model)
        self.switch_button.setToolTip("聚焦一个可切换的模型" if has_model else "先获取或添加一个模型")

    def sync_global_default(self, model_id: str, conn_title: str, *, has_models: bool = False) -> None:
        """摘要条绑定全局 assistantModelRef：显示全局默认模型与真正所属连接，不随浏览漂移。"""
        has_default = bool(str(model_id or "").strip())
        self.caption.setText("当前模型")
        shown = str(model_id or "") or "还没选默认模型"
        self.model_name.setText(shown)
        self.model_name.setToolTip(shown)
        self.model_name.setVisible(has_default)
        self.connection_label.setText(
            f"全局默认所属连接：{conn_title}" if (has_default and conn_title)
            else "全局默认所属连接：尚未指定")
        self.connection_label.setToolTip(
            "全局默认模型所属的供应商连接；左侧浏览切换不改变它，切换后下一轮提问生效")
        self.status_label.setVisible(False)
        self.switch_button.setEnabled(bool(has_default or has_models))
        self.switch_button.setToolTip("切换全局默认模型（下一轮提问生效）")
