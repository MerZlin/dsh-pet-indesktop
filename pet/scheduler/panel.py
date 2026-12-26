# -*- coding: utf-8 -*-
"""定时任务面板（SPEC v3 §3.4）：新建 + 列表 + 每行操作 + 总开关 + 诚实边界。

**设置页零新增行**（D15）：开关与入口在面板里，不在设置页——"暂停定时任务"是任务现场
命令，按 `docs/SETTINGS-CHANGE-GATES.md` 的准入第 2 条本就该留在面板/右键菜单。

面板只通过调度器的方法改（不直接写文件）；它读的是调度器内存快照，**不缓存**——
所以"面板暂停后 `schedule_list` 立即可见 `state=paused`"（§4.3-8）是同一条真值的推论。

**「新建」不是第二套调度**（2026-12-05，45 完整性审计 R1）：这一格只做两件事——收一句
"什么时候 + 提醒什么"，然后把 draft 交给 `SchedulerService.create_task`。校验、凭据闸、
确定性确认卡、落盘、审计、`rearm()` 全在既有创建面上，面板既不多写一个字节的文件，也
不多排一张表。设置页那行说明（`settings_copy.EXEC_SCHEDULER_DESC`：开关、增删与暂停都在
面板里）因此成立；它成立的前提就是这一格真的在。

**关着总开关就不开放新建**（C-S3）：按钮与旁边的提示都由 `_new_task_allowed()` 一条判据
派生，而这条判据读的就是创建面自己的开关（`SchedulerService.is_enabled`）。所以用户不会
填完才收到 `denied_scheduler_disabled`；把开关拨回来，既有新建流程原样恢复。
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import uuid

from PySide6.QtCore import QObject, Qt, Signal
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
from .new_task import NewTaskDialog, FAILED_CODE, refusal_text
from .. import platform_facts, qt_delivery

__all__ = ["SchedulerPanel"]

log = logging.getLogger(__name__)

HONESTY_TEXT = (
    "应用不在运行时不会触发：关机/未启动期间的定时任务只在下次启动时按宽限窗补最新一次，"
    "睡眠期间不会唤醒机器。每次触发都会留下一条可查的结局记录。"
)
#: 总开关关着时「新建」旁边的那句话（**唯一**一份措辞：按钮、提示与两处入口守卫共用
#: 同一个判据，见 `_new_task_allowed`）。
NEW_TASK_DISABLED_HINT = "先打开总开关才能新建"
_COLUMNS = ("任务", "计划", "下次", "上次结果", "状态")


class _CreatedHop(QObject):
    """面板工作线程 → GUI 线程的**唯一**出口：只带纯数据。

    为什么不用面板自己的信号：面板是 QWidget。工作线程的闭包只要抓住它，"最后一次
    Python 释放发生在哪个线程"就交给了工作线程——面板被 `deleteLater` 销毁之后，闭包
    仍握着它的 Python 壳，`threading.Thread.run` 收尾的 `finally: del self._target` 就在
    非 GUI 线程上放手，C++ 析构随之落在那里（`pet/qt_delivery.py` 记的那族堆腐蚀）。

    跳板不是控件、也不认识面板；属主是面板（跳板随面板一起销毁）。面板已经不在了时
    `qt_delivery.channel` 的投递口自己拒绝，这一次结果就没有接收方，工作线程只记一句
    就丢掉——与 `pet/assistant/offthread.py::ResultPort` 是同一条路子。

    两条通道各带自己的载荷：`posted` 是"新建"的 `(task_id, 拒绝码)`；`receipts` 是定时
    回执那一次读数（五个事实的纯字典）。
    """

    posted = Signal(str, str)  # task_id, 拒绝码
    receipts = Signal(object)  # receipt_delivery_facts() 的那五个事实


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
        # 关闭态的原因就摆在「新建」旁边：禁用按钮本身不会说明为什么按不动，而底部那行
        # 状态还要轮流显示降级/问题/空态，随手一次刷新就会把它盖掉（C-S3）。
        self.new_task_hint = QLabel(NEW_TASK_DISABLED_HINT, self)
        self.new_task_hint.setObjectName("schedulerNewTaskHint")
        top.addWidget(self.new_task_hint)
        self.new_button = QPushButton("新建", self)
        self.new_button.setObjectName("schedulerNewTaskButton")
        self.new_button.setToolTip("加一条提醒：选一个时刻，写一句话")
        self.new_button.setAccessibleName("新建普通定时提醒")
        self.new_button.clicked.connect(self._on_new_task)
        top.addWidget(self.new_button)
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
        self.receipt_status = QLabel("", self)
        self.receipt_status.setWordWrap(True)
        layout.addWidget(self.receipt_status)

        honesty = QLabel(HONESTY_TEXT, self)
        honesty.setTextFormat(Qt.TextFormat.PlainText)
        honesty.setWordWrap(True)
        honesty.setObjectName("schedulerHonesty")
        layout.addWidget(honesty)

        #: 工作线程到 GUI 线程的唯一出口：只带纯数据（见 `_CreatedHop`）。
        self._hop = _CreatedHop(self)
        self._hop.posted.connect(self._on_created, Qt.ConnectionType.QueuedConnection)
        self._hop.receipts.connect(self._on_receipts, Qt.ConnectionType.QueuedConnection)
        #: 一次「信号 → 刷回执行」在飞 / 又攒了一次（读数不并发，但第二次不丢）。
        self._receipts_busy = False
        self._receipts_pending = False
        #: 一次「新建」在飞（确认卡没答完）。在飞期间按钮保持禁用：中途把总开关拨开
        #: 不许把按钮重新点亮——那会允许同一格再提交第二条。
        self._creating = False
        #: 排队连接：信号从哪儿发出都不在那一栈上算回执状态（见 `_request_receipts`）。
        self._service.receipt_status_changed.connect(
            self._request_receipts, Qt.ConnectionType.QueuedConnection)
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
        allowed = self._sync_new_task_state()
        if self._service.degraded:
            self.status.setText("定时任务定义文件读不出来，已进入只读降级：不会触发任何任务。")
        elif problems:
            self.status.setText(f"有 {len(problems)} 条任务需要你看一眼（失败/结果未知/已自动暂停）。")
        elif not rows:
            self.status.setText(
                "还没有定时任务。点上面的「新建」加一条，或在对话里让肥鱼安排。"
                if allowed
                else "还没有定时任务。"
            )
        else:
            self.status.setText("")
        self._refresh_actions()
        self._refresh_receipts()

    def _new_task_allowed(self) -> bool:
        """「新建」这一刻能不能按——**唯一**判据（按钮、提示、两处入口守卫都从它派生）。

        开关认创建面（`SchedulerService.is_enabled`），不自己再读一遍配置：`create_task`
        拒绝的正是这条判据（`denied_scheduler_disabled`），面板按另一份判据放过，用户就会
        填完才被拒（C-S3）。配置只作为没有该访问器的替身服务的兜底；两者都读不到时按关
        处理（fail-closed：宁可少开一格，也不许诺一次注定被拒的创建）。
        """
        if self._service.degraded:
            return False
        check = getattr(self._service, "is_enabled", None)
        if callable(check):
            return bool(check())
        if self._config is not None:
            return bool(self._config.get("scheduler_enabled", False))
        return False

    def _sync_new_task_state(self) -> bool:
        """把「新建」按钮与旁边那句提示刷成真实开关的样子；返回这一刻能不能按。

        提示与禁用只此一处落笔：关闭态显示「先打开总开关」，降级态由底部状态说明原因
        （那里的话是"定义文件读不出来"，与开关无关，不能拿开关的话去顶替）。
        """
        allowed = self._new_task_allowed()
        self.new_button.setEnabled(allowed and not self._creating)
        self.new_task_hint.setVisible(not allowed and not self._service.degraded)
        return allowed

    def _refresh_receipts(self) -> None:
        """同步刷表：`refresh()` 已经在 GUI 线程上重排整张表，顺手把回执行也算一遍。

        信号那条路不走这里（见 `_request_receipts`）：它是"用户动作之后的整表重画"的
        一部分，读的就是内存里那五个事实。
        """
        self._apply_receipt_facts(self._service.receipt_delivery_facts())

    def _request_receipts(self) -> None:
        """`receipt_status_changed` → 一次异步读数（**不在发射者的调用栈里读**）。

        信号由调度器在提交/投递收口时发，发射方可能是 GUI 线程的定时器，也可能是工作
        线程；无论哪种，面板都不在那一栈上同步算一遍（排队连接已经把它们分开）。读数与
        画表再分一次：工作线程只取那五个事实（纯数据），回音经跳板回 GUI 线程才落标签——
        这条读现在很便宜，但它是"面板状态"的一部分，将来变贵不该悄悄变成一帧卡顿。

        一次在飞只排一趟：读的这段时间里又来一次，就在落地之后再读（不并发，也不丢）。
        """
        if self._receipts_busy:
            self._receipts_pending = True
            return
        self._receipts_busy = True
        service = self._service
        post = qt_delivery.channel(self._hop, "receipts")

        def _run() -> None:
            try:
                facts = dict(service.receipt_delivery_facts() or {})
            except Exception:  # noqa: BLE001 - 读不出来是一条日志，不是一次崩溃
                log.exception("定时回执状态读取失败")
                # 仍然回一拍（载荷是 `None`）：面板据此收掉"在飞"并保留上一次那一行，
                # 下一次信号才有机会再读——失败的读数不许把这一格卡死。
                facts = None
            if not post(facts):
                # 面板已经销毁（跳板跟着它走了）：正常收口，不是错误，但要有据可查。
                log.info("定时任务面板已关闭，本次回执状态没有接收方")

        threading.Thread(target=_run, name="scheduler-receipts", daemon=True).start()

    def _on_receipts(self, facts) -> None:
        """一次读数回到 GUI 线程：落标签；读的这段时间里又攒了一次就再读一趟。

        `facts is None` = 那次读失败了（工作线程已经记过一条日志）：保留上一次那一行，
        不画成"什么都没有"——读不到 ≠ 没有待同步的回执。
        """
        self._receipts_busy = False
        pending, self._receipts_pending = self._receipts_pending, False
        if facts is not None:
            self._apply_receipt_facts(facts)
        if pending:
            self._request_receipts()

    def _apply_receipt_facts(self, facts) -> None:
        """把那五个事实画成一行（**唯一**一份措辞：同步刷表与信号回音都走它）。"""
        facts = dict(facts or {})
        parts = []
        if facts.get("pending"):
            parts.append(f"{facts['pending']} 条定时回执待同步")
        if facts.get("gap"):
            parts.append("定时回执有缺口，记录可能不完整")
        if facts.get("projection_full"):
            parts.append("助手回执存储已满")
        if facts.get("backpressure"):
            parts.append("暂不能通过助手新增定时任务；已有任务仍可取消")
        self.receipt_status.setText("；".join(parts))
        self.receipt_status.setVisible(bool(parts))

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
        from ..services.scheduler import set_scheduler_enabled

        if not set_scheduler_enabled(self._config, wanted, lambda: self._service):
            self._revert_toggle(previous)
            self._warn_save_failed()
            return
        self.refresh()

    def _revert_toggle(self, previous: bool) -> None:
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
        cancelled = self._service.cancel_task(task_id)
        self.refresh()
        if not cancelled:
            self.status.setText("未能保存取消；请检查定时任务存储后重试。")

    # ---- 新建 ------------------------------------------------------------

    def _on_new_task(self) -> None:
        """收一个时刻 + 一句话，然后交给**既有**创建面（`create_task`）。

        关闭态下按钮本来就是禁用的（点不出来）；这里的守卫是给"绕过按钮的调用"兜底，
        顺便把按钮/提示按真实开关重新对齐——与 `refresh()` 共用同一条判据。在飞期间也
        不再开第二格：那一格提交的是同一份服务上的第二笔创建。
        """
        allowed = self._sync_new_task_state()
        if not allowed or self._creating:
            return
        dialog = NewTaskDialog(parent=self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        draft = dialog.draft() if accepted else None
        dialog.deleteLater()
        if draft is not None:
            self._submit_new_task(draft)

    def _submit_new_task(self, draft: dict) -> None:
        """在 worker 线程里等确认卡（**不能在 GUI 线程同步等**）。

        `create_task` 会阻塞到用户答卡（最长 `model.SCHEDULE_CONFIRM_TIMEOUT_S` 秒），而
        卡本身的建窗请求是 queued 到 GUI 线程的：在 GUI 线程里同步等它，等来的是"5 秒没
        有任何窗口，然后按不可展示失败"（`goal_schedule.rearm` 的文档记的是同一条约束）。
        """
        if self._creating or not self._new_task_allowed():
            self._sync_new_task_state()
            return
        self._creating = True
        self._sync_new_task_state()
        self.status.setText("正在创建：确认卡里点「创建」才生效。")
        draft = dict(draft or {})
        # 工作线程只拿这三样：服务、draft、投递口。**不许**闭包 `self`——面板是 QWidget，
        # 线程抓着它等于把它的 C++ 析构交给这个线程（见 `_CreatedHop`）。
        service = self._service
        post = qt_delivery.channel(self._hop, "posted")

        def _run() -> None:
            try:
                task, code = service.create_task(
                    draft, turn=f"panel:{uuid.uuid4().hex}"
                )
            except Exception:  # noqa: BLE001 - 建不出来是一句话，不是一次崩溃
                log.exception("面板新建定时任务失败")
                task, code = None, FAILED_CODE
            task_id = str((task or {}).get("task_id") or "")
            code = str(code or "")
            if not post(task_id, code):
                # 面板已经销毁（跳板跟着它走了）：正常收口，不是错误，但要有据可查。
                log.info(
                    "定时任务面板已关闭，本次创建结果没有接收方（task=%s code=%s）",
                    task_id or "—",
                    code or "—",
                )

        threading.Thread(target=_run, name="scheduler-create", daemon=True).start()

    def _on_created(self, task_id: str, code: str) -> None:
        """一次创建有结果（GUI 线程）：先让表重新排上，再说清楚成没成。"""
        self._creating = False
        self.refresh()
        if code or not task_id:
            self.status.setText(refusal_text(code))
            return
        row = next(
            (item for item in self._service.snapshot() if item.get("task_id") == task_id), {}
        )
        self.status.setText(
            f"已创建「{row.get('title') or ''}」，下次：{row.get('next_fire') or '—'}。"
        )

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
