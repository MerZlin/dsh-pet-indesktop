# -*- coding: utf-8 -*-
"""定时任务面板（SPEC v3 §3.4）：列表 + 每行操作 + 总开关 + 诚实边界。

**设置页零新增行**（D15）：开关与入口在面板里，不在设置页——"暂停定时任务"是任务现场
命令，按 `docs/SETTINGS-CHANGE-GATES.md` 的准入第 2 条本就该留在面板/右键菜单。

面板只通过调度器的方法改（不直接写文件）；它读的是调度器内存快照，**不缓存**——
所以"面板暂停后 `schedule_list` 立即可见 `state=paused`"（§4.3-8）是同一条真值的推论。
"""

from __future__ import annotations

import logging
import os
import subprocess

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from . import model
from .. import platform_facts

__all__ = ["SchedulerPanel"]

log = logging.getLogger(__name__)

HONESTY_TEXT = (
    "应用不在运行时不会触发：关机/未启动期间的定时任务只在下次启动时按宽限窗补最新一次，"
    "睡眠期间不会唤醒机器。每次触发都会留下一条可查的结局记录。"
)
_COLUMNS = ("任务", "计划", "下次", "上次结果", "状态")


class SchedulerPanel(QDialog):
    """任务面板（非模态，可重复打开；关闭即销毁）。"""

    def __init__(self, service, *, config=None, parent=None) -> None:
        super().__init__(parent)
        self._service = service
        self._config = config
        self.setObjectName("schedulerPanel")
        self.setWindowTitle("定时任务")
        self.setModal(False)
        self.resize(860, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        top = QHBoxLayout()
        self.enable_box = QCheckBox("启用定时任务", self)
        self.enable_box.setObjectName("schedulerEnabledToggle")
        self.enable_box.toggled.connect(self._on_enabled_toggled)
        top.addWidget(self.enable_box)
        top.addStretch(1)
        self.pause_all_button = QPushButton("暂停全部", self)
        self.pause_all_button.clicked.connect(self._on_pause_all)
        top.addWidget(self.pause_all_button)
        self.open_dir_button = QPushButton("打开数据文件位置", self)
        self.open_dir_button.clicked.connect(self._on_open_dir)
        top.addWidget(self.open_dir_button)
        layout.addLayout(top)

        self.table = QTableWidget(0, len(_COLUMNS), self)
        self.table.setObjectName("schedulerTable")
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        layout.addWidget(self.table, 3)

        actions = QHBoxLayout()
        self.pause_button = QPushButton("暂停/恢复", self)
        self.pause_button.clicked.connect(self._on_toggle_pause)
        actions.addWidget(self.pause_button)
        self.cancel_button = QPushButton("取消任务", self)
        self.cancel_button.clicked.connect(self._on_cancel)
        actions.addWidget(self.cancel_button)
        self.history_button = QPushButton("查看历史", self)
        self.history_button.clicked.connect(self._on_history)
        actions.addWidget(self.history_button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.history_view = QPlainTextEdit(self)
        self.history_view.setObjectName("schedulerHistory")
        self.history_view.setReadOnly(True)
        self.history_view.setMaximumHeight(120)
        layout.addWidget(self.history_view, 1)

        self.status = QLabel("", self)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        honesty = QLabel(HONESTY_TEXT, self)
        honesty.setTextFormat(Qt.TextFormat.PlainText)
        honesty.setWordWrap(True)
        honesty.setObjectName("schedulerHonesty")
        layout.addWidget(honesty)

        self.refresh()

    # ---- 数据 ------------------------------------------------------------

    def refresh(self) -> None:
        rows = self._service.snapshot()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            badge = row.get("badge") or ""
            title = row.get("title") or ""
            if badge:
                title = f"{badge} {title}"
            values = (
                title,
                row.get("human_schedule") or "",
                row.get("next_fire") or "",
                row.get("last_end_text") or "",
                _state_text(row),
            )
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                self.table.setItem(index, column, item)
        if self._config is not None:
            self.enable_box.blockSignals(True)
            self.enable_box.setChecked(bool(self._config.get("scheduler_enabled", False)))
            self.enable_box.blockSignals(False)
        problems = [row for row in rows if row.get("badge")]
        if self._service.degraded:
            self.status.setText("定时任务定义文件读不出来，已进入只读降级：不会触发任何任务。")
        elif problems:
            self.status.setText(f"有 {len(problems)} 条任务需要你看一眼（失败/结果未知/已自动暂停）。")
        elif not rows:
            self.status.setText("还没有定时任务。可以在对话里让肥鱼安排，或在任务面板外创建。")
        else:
            self.status.setText("")
        self._refresh_actions()

    def selected_task_id(self) -> str:
        indexes = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not indexes:
            return ""
        rows = self._service.snapshot()
        position = indexes[0].row()
        if 0 <= position < len(rows):
            return str(rows[position].get("task_id") or "")
        return ""

    def _refresh_actions(self) -> None:
        has_selection = bool(self.selected_task_id())
        for button in (self.pause_button, self.cancel_button, self.history_button):
            button.setEnabled(has_selection)

    # ---- 操作 ------------------------------------------------------------

    def _on_enabled_toggled(self, checked: bool) -> None:
        """总开关：**先落盘、再动内核**；落不下去就回退界面并说清楚。

        原来的顺序是"保存失败也照样 `on_enabled_changed(checked)`"：界面显示已开启、
        内核被启动，而磁盘上还是关的——重启后任务一条都不跑，用户却记得自己开过。
        开关这条路径没有"下次再存"的机会（面板关掉草稿就没了），所以失败只有一种
        正确结局：回到原状态 + 明确告诉用户没保存。
        """
        if self._config is None:
            return
        wanted = bool(checked)
        previous = bool(self._config.get("scheduler_enabled", False))
        if wanted == previous:
            return
        if not self._persist(wanted):
            self._revert_toggle(previous)
            self._warn_save_failed()
            return
        notify = getattr(self._service, "on_enabled_changed", None)
        if callable(notify):
            notify(wanted)
        self.refresh()

    def _persist(self, wanted: bool) -> bool:
        """写 `scheduler_enabled` 并落盘；返回"盘上真的变了"（异常与 `False` 同结论）。"""
        try:
            self._config.set("scheduler_enabled", bool(wanted))
            save = getattr(self._config, "save", None)
            if not callable(save):
                # 没有 save 的装配点（只读替身/内存配置）：`set` 就是全部真相。
                return True
            return save() is not False
        except Exception:  # noqa: BLE001 - 面板不许因保存失败炸掉
            log.exception("保存定时任务开关失败")
            return False

    def _revert_toggle(self, previous: bool) -> None:
        """把界面与内存值一起退回原状态（只退回界面 → 下一次保存会偷偷把它带上）。"""
        try:
            self._config.set("scheduler_enabled", bool(previous))
        except Exception:  # noqa: BLE001
            log.exception("回退定时任务开关的内存值失败")
        self.enable_box.blockSignals(True)
        self.enable_box.setChecked(bool(previous))
        self.enable_box.blockSignals(False)
        self.refresh()

    def _warn_save_failed(self) -> None:
        """可见提示：带上配置文件路径，否则"为什么没存上"用户无从查起。

        正文是**纯文本**：`QMessageBox` 不渲染 Markdown，写成 `**磁盘上**` 会让用户
        看到一串星号。要强调就用中文引号，别用排版语法。
        """
        path = str(getattr(self._config, "path", "") or "")
        QMessageBox.warning(
            self,
            "保存失败",
            "定时任务总开关没有写入磁盘，已经回到原来的状态。\n\n"
            "任务是否运行跟着磁盘上的开关走（不是这一格勾选），所以这次改动没有生效。"
            + (f"\n\n配置文件：{path}" if path else ""),
        )

    def _on_pause_all(self) -> None:
        count = self._service.pause_all(reason="user")
        self.status.setText(f"已暂停 {count} 条任务。" if count else "没有启用中的任务。")
        self.refresh()

    def _on_toggle_pause(self) -> None:
        task_id = self.selected_task_id()
        if not task_id:
            return
        task = self._service.task_by_id(task_id) or {}
        if task.get("state") == model.STATE_PAUSED:
            self._service.resume_task(task_id)
        else:
            self._service.pause_task(task_id, reason="user")
        self.refresh()

    def _on_cancel(self) -> None:
        task_id = self.selected_task_id()
        if not task_id:
            return
        self._service.cancel_task(task_id)
        self.refresh()

    def _on_history(self) -> None:
        task_id = self.selected_task_id()
        if not task_id:
            return
        records = self._service.history(task_id, limit=20)
        if not records:
            self.history_view.setPlainText("（读不到历史记录：审计文件可能已被轮转或删除）")
            return
        lines = [
            f"{record.get('ts_wall') or ''} {record.get('event')} "
            f"{record.get('status') or ''}/{record.get('code') or ''}"
            for record in records
        ]
        self.history_view.setPlainText("\n".join(lines))

    def _on_open_dir(self) -> None:
        paths = self._service.store_paths()
        target = str(paths.get("tasks"))
        directory = os.path.dirname(target) or "."
        try:
            if platform_facts.is_windows():
                os.startfile(directory)  # noqa: S606 - 打开资源管理器是用户显式动作
            elif platform_facts.is_macos():
                subprocess.Popen(["open", directory])  # noqa: S603,S607
            else:
                subprocess.Popen(["xdg-open", directory])  # noqa: S603,S607
        except Exception:  # noqa: BLE001
            log.exception("打开定时任务数据目录失败")
            self.status.setText(f"数据文件在：{target}")


def _state_text(row: dict) -> str:
    state = row.get("state") or ""
    paused = row.get("paused_text") or ""
    return paused if state == model.STATE_PAUSED and paused else {
        model.STATE_ENABLED: "启用中",
        model.STATE_PAUSED: "已暂停",
        model.STATE_CANCELLED: "已取消",
        model.STATE_FINISHED: "已完成",
    }.get(state, str(state))
