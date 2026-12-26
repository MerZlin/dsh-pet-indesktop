# -*- coding: utf-8 -*-
"""创建/取消定时任务的确认卡（SPEC v3 §2.7.3 / §6.3-3）。

防伪造纪律与 v2 的 `ExecConfirmDialog` 逐条同构：标题、区块名、按钮**全部由程序生成**，
模型给的文本只进数据区（纯文本、去控制符/双向符、可滚动）；默认焦点在"取消/保留"一侧；
`Enter`/`Space` 永不构成允许；按钮在滚动区之外的固定页脚里（长文本挤不走它）。

与 v2 的差别只有两处，都是 spec 定的：

- **确认预算与写确认条同一份**（`model.USER_CONFIRM_TIMEOUT_S`，120 s）：两处都是"等人
  点一下才允许一次写入"，窗口长短不同会让同一件事在两处难度不同；超时仍然等于不创建
  （"超时即创建"会绕过用户确认）。
- **卡上不给 `task_id`、内部路径、模型给的理由**——理由属"说服材料"，确认卡不是说服界面。

真实点击判定复用 v2 的 `_GuardedButton`（"用按钮 API 假装用户点了"必须拦下）：一个
进程里只有一处实现，才不会出现"这扇门拦了、那扇门忘了"。它和父窗归一、纯文本清洗一起
住在 `pet/confirm_ui.py`（**不依赖 pet.chat**）——本模块顶层不许 import chat：
no-chat 打包变体里定时任务的创建/取消会因此永远 `no_surface`。
"""

from __future__ import annotations

import itertools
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
)
from shiboken6 import isValid

from .. import qt_delivery
from ..confirm_ui import _GuardedButton, sanitize_display, widget_parent
from . import model, policy, timeline

__all__ = ["DECISION_VALUES", "QtScheduleConfirm", "ScheduleConfirmDialog"]

log = logging.getLogger(__name__)

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_EXPIRED = "expired"
DECISION_NO_SURFACE = "no_surface"
DECISION_VALUES = (DECISION_ALLOW, DECISION_DENY, DECISION_EXPIRED, DECISION_NO_SURFACE)

#: 展示期最多等多久"窗口真的建出来"（GUI 忙时别把确认预算算进去）。
_SHOW_TIMEOUT_S = 5.0
_CONTENT_MAX_HEIGHT = 260


def cancel_card(task: dict, *, future_only=False) -> dict:
    action = task.get("action") or {}
    if action.get("class") == model.ACTION_HARNESS_MEMORY:
        label = "工作区助手记忆"
    elif future_only:
        label = "提醒"
    else:
        label = policy.human_action(action)
    return {"kind": "cancel", "title": str(task.get("title") or ""),
            "human_schedule": timeline.human_schedule(task), "action": label,
            "future_only": future_only, "timeout_s": model.SCHEDULE_CONFIRM_TIMEOUT_S}


def _rows_for(card: dict) -> list[tuple[str, str]]:
    """卡的区块（全部程序生成；值来自可信端复算，不是模型原文）。"""
    if str(card.get("kind") or "") == "cancel":
        return [
            ("任务", str(card.get("title") or "")),
            ("计划", str(card.get("human_schedule") or "")),
            ("动作", str(card.get("action") or "")),
            ("取消后", "只取消未来触发，已经发生的提醒或写入不会撤销。" if card.get("future_only")
             else "这个任务不会再生效，也不能恢复。"),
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
    if card.get("enable_service"):
        rows.insert(0, ("开启定时服务并安排本条", "已有启用任务也会恢复按规则检查。"))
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
        timeout_s = float(card.get("timeout_s") or model.SCHEDULE_CONFIRM_TIMEOUT_S)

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
        allow_text = "确认取消" if self._cancel_card else "创建"
        if card.get("enable_service"):
            allow_text = "开启并安排"
        self.allow_button = _GuardedButton(allow_text, footer)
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
        if decision == DECISION_ALLOW and time.monotonic() >= self._deadline_mono:
            decision = DECISION_EXPIRED
        self._decision = str(decision)
        self._timer.stop()
        self.accept()
        if self._on_decided is not None:
            self._on_decided(self._decision)

    def reject(self) -> None:
        self._emit(DECISION_DENY)

    def _tick(self) -> None:
        remaining = self._deadline_mono - time.monotonic()
        if remaining <= 0:
            self.countdown.setText("已超时，不会创建（也不会取消）。")
            self._timer.stop()
            self._emit(DECISION_EXPIRED)
            return
        self.countdown.setText(f"还剩 {max(1, round(remaining))} 秒未操作将自动取消")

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
    """一次确认的跨线程载荷：**纯 Python**，一个 QWidget/QDialog 都不许挂。

    `confirm()` 在 worker 线程等，这个对象就活在那根线程的帧里。这一次建出来的卡另存在
    `QtScheduleConfirm._dialogs`（GUI 线程侧按 `token` 找回）。卡一旦进了这里，用户关掉它
    之后 `WA_DeleteOnClose` 删的是 C++ 对象、Python 壳仍挂在 worker 帧上：`confirm()`
    返回时最后一次释放落在 worker 线程，QDialog 就在非 GUI 线程里析构
    （`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。
    """

    card: dict
    shown: threading.Event
    decided: threading.Event
    decision: str = ""
    token: int = 0


class _Bridge(QObject):
    show_requested = Signal(object)
    close_requested = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.confirmer: "QtScheduleConfirm | None" = None
        self.show_requested.connect(self._on_show, Qt.ConnectionType.QueuedConnection)
        self.close_requested.connect(self._on_close, Qt.ConnectionType.QueuedConnection)

    def _on_show(self, pending: _Pending) -> None:
        if self.confirmer is not None:
            self.confirmer._present(pending)  # noqa: SLF001 - GUI 线程侧的唯一入口

    def _on_close(self, pending: _Pending) -> None:
        # 卡只在 GUI 线程手里（`_dialogs`）；worker 那侧没有引用可按。
        if self.confirmer is not None:
            self.confirmer.close(pending.token)  # noqa: SLF001 - GUI 线程侧的唯一入口


class QtScheduleConfirm(QObject):
    """确认面的产品实现：GUI 线程建窗、调用线程等决定（≤ `SCHEDULE_CONFIRM_TIMEOUT_S`）。

    `confirm(card)` 可能在**任何**线程被调用（工具 handler 跑在对话 worker 线程上）：
    它把建窗请求 queued 到 GUI 线程，然后在本线程等 `decided` 事件——不轮询、不 sleep。
    没有 QApplication / 建不出窗口 → `no_surface`（fail-closed：绝不"没人点也建"）。
    """

    def __init__(self, *, parent_provider=None) -> None:
        super().__init__()
        self._parent_provider = parent_provider
        self._lock = threading.Lock()
        self._bridge: _Bridge | None = None
        self._tokens = itertools.count(1)
        self._post_show = None
        self._post_close = None
        #: 这一次建出来的卡（GUI 线程侧唯一的持有者）。键是单调 token：`id(pending)`
        #: 会在旧对象回收后被复用，拿它当键会把两张卡认成同一张。
        self._dialogs = qt_delivery.SurfaceRegistry("schedule-confirm")
        self._ensure_bridge()

    def _ensure_bridge(self) -> _Bridge | None:
        app = QApplication.instance()
        if app is None:
            return None
        if self._bridge is None:
            if app.thread() is not QThread.currentThread():
                return None
            self._bridge = _Bridge(self)
            self._bridge.confirmer = self
            # 投递口在这里（GUI 线程）建好：worker 只拿这两个函数，属主没了就返回 False。
            self._post_show = qt_delivery.channel(self._bridge, "show_requested")
            self._post_close = qt_delivery.channel(self._bridge, "close_requested")
        return self._bridge

    def confirm(self, card: dict) -> str:
        bridge = self._ensure_bridge()
        if bridge is None or QThread.currentThread() is bridge.thread():
            return DECISION_NO_SURFACE
        post_show = self._post_show
        post_close = self._post_close
        with self._lock:
            token = next(self._tokens)
        pending = _Pending(card=dict(card or {}), shown=threading.Event(),
                           decided=threading.Event(), token=token)
        if post_show is None or not post_show(pending):
            # 投递口拒绝 = 属主（确认面）已经销毁：这一次没有界面可按，不是异常。
            log.info("定时任务确认卡没有投递口（确认面已销毁）：本次按不可展示收场")
            return DECISION_NO_SURFACE
        if not pending.shown.wait(_SHOW_TIMEOUT_S):
            with self._lock:
                pending.decision = DECISION_NO_SURFACE
            post_close(pending)
            return DECISION_NO_SURFACE
        timeout_s = float(card.get("timeout_s") or model.SCHEDULE_CONFIRM_TIMEOUT_S)
        if not pending.decided.wait(timeout_s + 1.0):
            post_close(pending)
            return DECISION_EXPIRED
        return pending.decision or DECISION_DENY

    # ---- GUI 线程侧 ------------------------------------------------------

    def present(self, card: dict, on_decided) -> int:
        """在 GUI 线程显示同一张非阻塞确认卡；返回这一次的 **token**（纯数据）。

        调用方（`HostOperations`）只该留下这个 token：卡由确认面自己在 `_dialogs` 里持有，
        按 token 找回。**别把卡写回调用方的 `_Pending`**——那份载荷活在别的线程的帧上，
        最后一次释放就会落在那个线程上（`pet/qt_delivery.py` 记的那族）。
        """
        with self._lock:
            token = next(self._tokens)
        dialog = self._build_dialog(card, on_decided)
        self._track_dialog(token, dialog)
        self._show_dialog(dialog)
        return token

    def _build_dialog(self, card, on_decided):
        try:
            parent = self._parent_provider() if self._parent_provider is not None else None
        except Exception:  # noqa: BLE001
            log.exception("定时任务确认卡的父窗取用失败")
            parent = None
        dialog = ScheduleConfirmDialog(card, parent=widget_parent(parent))
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.bind(on_decided)
        return dialog

    @staticmethod
    def _show_dialog(dialog):
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _track_dialog(self, token: int, dialog) -> None:
        """把这一次的卡登记在 GUI 线程手里：worker 侧一个引用都不留。"""
        self._dialogs.track(token, dialog)

    def close(self, token: int) -> bool:
        """按 token 找回这一次的卡并关掉。找不回来 → 丢弃并留一句，不静默。"""
        dialog = self._dialogs.take(token)
        if dialog is None:
            log.info("确认卡已经不在了，关闭请求丢弃（token=%s）", token)
            return False
        if not isValid(dialog):
            log.info("确认卡已经销毁，关闭请求丢弃（token=%s）", token)
            return False
        dialog.close()
        return True

    def _present(self, pending: _Pending) -> None:
        with self._lock:
            if pending.decision:
                return
        def _on_decided(decision: str) -> None:
            with self._lock:
                if pending.decision:
                    return
                pending.decision = str(decision)
            pending.decided.set()

        try:
            dialog = self._build_dialog(pending.card, _on_decided)
        except Exception:  # noqa: BLE001 - report failed presentation without waiting out the queue
            log.exception("定时任务确认卡建不出来（本次按不可展示处理）")
            _on_decided(DECISION_NO_SURFACE)
            pending.shown.set()
            return
        self._track_dialog(pending.token, dialog)
        with self._lock:
            if pending.decision:
                self._dialogs.take(pending.token)
                dialog.deleteLater()
                return
        self._show_dialog(dialog)
        pending.shown.set()
