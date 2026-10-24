# -*- coding: utf-8 -*-
"""创建/取消定时任务的确认卡（SPEC v3 §2.7.3 / §6.3-3）。

防伪造纪律与 v2 的 `ExecConfirmDialog` 逐条同构：标题、区块名、按钮**全部由程序生成**，
模型给的文本只进数据区（纯文本、去控制符/双向符、可滚动）；默认焦点在"取消/保留"一侧；
`Enter`/`Space` 永不构成允许；按钮在滚动区之外的固定页脚里（长文本挤不走它）。

与 v2 的差别只有两处，都是 spec 定的：

- **超时 40 秒**（`SCHEDULE_CONFIRM_TIMEOUT_S`）：写配置的等待不需要执行等待那么长，
  而"超时即创建"会绕过用户确认。
- **卡上不给 `task_id`、内部路径、模型给的理由**——理由属"说服材料"，确认卡不是说服界面。

真实点击判定复用 v2 的 `_GuardedButton`（"用按钮 API 假装用户点了"必须拦下）：一个
进程里只有一处实现，才不会出现"这扇门拦了、那扇门忘了"。它和父窗归一、纯文本清洗一起
住在 `pet/confirm_ui.py`（**不依赖 pet.chat**）——本模块顶层不许 import chat：
no-chat 打包变体里定时任务的创建/取消会因此永远 `no_surface`。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..confirm_ui import _GuardedButton, sanitize_display, widget_parent
from . import model

__all__ = ["DECISION_VALUES", "QtScheduleConfirm", "ScheduleConfirmDialog"]

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_EXPIRED = "expired"
DECISION_NO_SURFACE = "no_surface"
DECISION_VALUES = (DECISION_ALLOW, DECISION_DENY, DECISION_EXPIRED, DECISION_NO_SURFACE)

#: 展示期最多等多久"窗口真的建出来"（GUI 忙时别把 40s 预算算进去）。
_SHOW_TIMEOUT_S = 5.0
_CONTENT_MAX_HEIGHT = 260


def _rows_for(card: dict) -> list[tuple[str, str]]:
    """卡的区块（全部程序生成；值来自可信端复算，不是模型原文）。"""
    if str(card.get("kind") or "") == "cancel":
        return [
            ("任务", str(card.get("title") or "")),
            ("计划", str(card.get("human_schedule") or "")),
            ("动作", str(card.get("action") or "")),
            ("取消后", "这个任务不会再生效，也不能恢复。"),
        ]
    rows = [
        ("标题", str(card.get("title") or "")),
        ("计划", str(card.get("human_schedule") or "")),
    ]
    nexts = card.get("next") or []
    if nexts:
        rows.append(("未来 3 次", "\n".join(str(item) for item in nexts)))
    rows.append(("时区", str(card.get("timezone") or "")))
    rows.append(("动作", str(card.get("action") or "")))
    params = card.get("params") or {}
    if params:
        rows.append(("参数", "\n".join(f"{name} = {value}" for name, value in params.items())))
    rows.append(("条件", str(card.get("condition") or "无条件")))
    rows.append(("分级", str(card.get("tier") or "")))
    rows.append(("无人策略", str(card.get("absent_policy") or "")))
    if card.get("egress"):
        rows.append(("外发", "无人时也会联网"))
    return rows


class ScheduleConfirmDialog(QDialog):
    """一次创建/取消的确认框（每次新建，没有任何跨请求状态）。"""

    def __init__(self, card: dict, *, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("scheduleConfirmDialog")
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._cancel_card = str(card.get("kind") or "") == "cancel"
        self.setWindowTitle("取消定时任务" if self._cancel_card else "创建定时任务")
        self._decision: str = ""
        self._on_decided = None
        timeout_s = int(card.get("timeout_s") or model.SCHEDULE_CONFIRM_TIMEOUT_S)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(10)

        headline = QLabel(
            "确认要取消这个定时任务吗？" if self._cancel_card else "确认要创建这个定时任务吗？",
            self,
        )
        headline.setTextFormat(Qt.TextFormat.PlainText)
        headline.setWordWrap(True)
        layout.addWidget(headline)

        self.body = QPlainTextEdit(self)
        self.body.setObjectName("scheduleConfirmBody")
        self.body.setReadOnly(True)
        self.body.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.body.setPlainText(
            "\n".join(
                f"{name}：{sanitize_display(value)}" for name, value in _rows_for(card)
            )
        )
        self.body.setMaximumHeight(_CONTENT_MAX_HEIGHT)
        layout.addWidget(self.body)

        self.countdown = QLabel("", self)
        self.countdown.setTextFormat(Qt.TextFormat.PlainText)
        self.countdown.setObjectName("scheduleConfirmCountdown")
        layout.addWidget(self.countdown)

        footer = QFrame(self)
        footer.setObjectName("scheduleConfirmFooter")
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.deny_button = QPushButton("保留任务" if self._cancel_card else "取消", footer)
        self.deny_button.setObjectName("scheduleConfirmDeny")
        self.deny_button.setAutoDefault(False)
        self.deny_button.setDefault(False)
        self.deny_button.clicked.connect(lambda: self._emit(DECISION_DENY))
        buttons.addWidget(self.deny_button)
        self.allow_button = _GuardedButton(
            "确认取消" if self._cancel_card else "创建", footer
        )
        self.allow_button.setObjectName("scheduleConfirmAllow")
        self.allow_button.setAutoDefault(False)
        self.allow_button.setDefault(False)
        self.allow_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.allow_button.pressed.connect(self._on_allow_pressed)
        self.allow_button.clicked.connect(self._on_allow_clicked)
        buttons.addWidget(self.allow_button)
        layout.addWidget(footer)

        self.setMinimumWidth(480)
        self.setMaximumWidth(720)

        self._deadline_mono = time.monotonic() + timeout_s
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._tick()

    # ---- 外部接线 --------------------------------------------------------

    def bind(self, on_decided) -> None:
        self._on_decided = on_decided

    @property
    def decision(self) -> str:
        return self._decision

    # ---- 真实点击判定 ----------------------------------------------------

    def _real_activation(self) -> bool:
        return self.isVisible() and QApplication.activeModalWidget() is self

    def _on_allow_pressed(self) -> None:
        return None

    def _on_allow_clicked(self) -> None:
        if not self.allow_button.had_real_press:
            return
        if not self._real_activation():
            return
        self._emit(DECISION_ALLOW)

    def _emit(self, decision: str) -> None:
        if self._decision:
            return
        self._decision = str(decision)
        if self._on_decided is not None:
            self._on_decided(self._decision)
        self.accept()

    def _tick(self) -> None:
        remaining = int(round(self._deadline_mono - time.monotonic()))
        if remaining <= 0:
            self.countdown.setText("已超时，不会创建（也不会取消）。")
            self._timer.stop()
            self._emit(DECISION_EXPIRED)
            return
        self.countdown.setText(f"还剩 {remaining} 秒未操作将自动取消")

    # ---- 键鼠 ------------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt 接口
        # Enter / Space 永不构成允许（沿用 v2 §1.7）。
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._emit(DECISION_DENY)
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        super().showEvent(event)
        self.deny_button.setFocus(Qt.FocusReason.OtherFocusReason)


@dataclass
class _Pending:
    card: dict
    shown: threading.Event
    decided: threading.Event
    decision: str = ""
    dialog: QWidget | None = None


class _Bridge(QObject):
    show_requested = Signal(object)
    close_requested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.confirmer: "QtScheduleConfirm | None" = None
        self.show_requested.connect(self._on_show, Qt.ConnectionType.QueuedConnection)
        self.close_requested.connect(self._on_close, Qt.ConnectionType.QueuedConnection)

    def _on_show(self, pending: _Pending) -> None:
        if self.confirmer is not None:
            self.confirmer._present(pending)  # noqa: SLF001 - GUI 线程侧的唯一入口

    def _on_close(self, pending: _Pending) -> None:
        dialog = pending.dialog
        if dialog is not None:
            dialog.close()


class QtScheduleConfirm(QObject):
    """确认面的产品实现：GUI 线程建窗、调用线程等决定（≤40s）。

    `confirm(card)` 可能在**任何**线程被调用（工具 handler 跑在对话 worker 线程上）：
    它把建窗请求 queued 到 GUI 线程，然后在本线程等 `decided` 事件——不轮询、不 sleep。
    没有 QApplication / 建不出窗口 → `no_surface`（fail-closed：绝不"没人点也建"）。
    """

    def __init__(self, *, parent_provider=None) -> None:
        super().__init__()
        self._parent_provider = parent_provider
        self._lock = threading.Lock()
        self._bridge: _Bridge | None = None
        self._ensure_bridge()

    def _ensure_bridge(self) -> _Bridge | None:
        app = QApplication.instance()
        if app is None:
            return None
        if self._bridge is None:
            if app.thread() is not QThread.currentThread():
                return None
            self._bridge = _Bridge()
            self._bridge.confirmer = self
        return self._bridge

    def confirm(self, card: dict) -> str:
        bridge = self._ensure_bridge()
        if bridge is None:
            return DECISION_NO_SURFACE
        pending = _Pending(card=dict(card or {}), shown=threading.Event(),
                           decided=threading.Event())
        bridge.show_requested.emit(pending)
        if not pending.shown.wait(_SHOW_TIMEOUT_S):
            return DECISION_NO_SURFACE
        timeout_s = int(card.get("timeout_s") or model.SCHEDULE_CONFIRM_TIMEOUT_S)
        if not pending.decided.wait(timeout_s + 1.0):
            bridge.close_requested.emit(pending)
            return DECISION_EXPIRED
        return pending.decision or DECISION_DENY

    # ---- GUI 线程侧 ------------------------------------------------------

    def _present(self, pending: _Pending) -> None:
        try:
            parent = self._parent_provider() if self._parent_provider is not None else None
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("定时任务确认卡的父窗取用失败（按无父窗展示）")
            parent = None
        # parent 必须是 QWidget：overlay 拓扑下 `app.win` 是 sprite 壳（QObject），直接当
        # parent 会在 QDialog 构造期 TypeError，而这里跑在 queued 槽里（同一先例见 app.py）。
        parent = widget_parent(parent)
        try:
            dialog = ScheduleConfirmDialog(pending.card, parent=parent)
        except Exception:  # noqa: BLE001 - 建窗在 queued 槽里：抛出去会被 Qt 吞掉，只留得下这条日志
            logging.getLogger(__name__).exception("定时任务确认卡建不出来（本次按不可展示处理）")
            return
        pending.dialog = dialog

        def _on_decided(decision: str) -> None:
            with self._lock:
                if pending.decision:
                    return
                pending.decision = str(decision)
            pending.decided.set()

        dialog.bind(_on_decided)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        pending.shown.set()
