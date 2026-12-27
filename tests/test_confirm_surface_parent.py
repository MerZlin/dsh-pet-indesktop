# -*- coding: utf-8 -*-
"""确认面的父窗归一：`QObject` 父窗不许把确认框变成 5s 后的 `no_surface`（2026-10-24）。

产品缺陷：overlay 拓扑下 `app.win` 是 `OverlayShell`（QObject，不是 QWidget），
`pet/scheduler/runtime.py` 把它交给 `QtScheduleConfirm(parent_provider=...)`，
而 `QDialog(parent=QObject())` 在**构造期**抛 `TypeError`。建窗跑在 queued 槽里，异常被
Qt 吞掉，调用线程只能等满 `_SHOW_TIMEOUT_S`（5s）再按 `no_surface` 收场——默认拓扑下
"让它建/取消定时任务"100% 失败，用户看到的是"没有可显示的窗口，跳过了"。

本文件钉住三条行为，每条都能证伪（把 `widget_parent` 换成恒等函数，1、3 立刻 5s 变红）：

1. `QObject` 父窗 → 卡照样建出来、决定照常回传（不是 `no_surface`）；
2. `QWidget` 父窗 → 仍然挂在那一个 parent 上（归一不许顺手把正常父窗丢掉）；
3. 受控执行 v2 的同族 `_present` 受同一条约束。

线程形状与产品一致：`confirm()` / `ask()` 在 worker 线程等，GUI 线程建窗，主线程泵事件
（不是 sleep 猜时序）；用户点击用 `Esc`（= 拒绝/取消），不投递鼠标事件。
"""

from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from pet.agent_exec.confirm import (
    DECISION_CANCELLED,
    ConfirmDeadline,
    ConfirmPresentation,
)
from pet.chat import exec_confirm
from pet.scheduler import create_confirm


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(app, predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def _in_thread(target) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def _schedule_dialogs(*, exclude=frozenset()) -> list[QWidget]:
    """当前**可见**的确认卡（关掉的卡在 deleteLater 之前仍留在 topLevelWidgets 里）。

    `exclude` 传**开工前**的顶层窗口集合：只认"这次新出现的那些"。仅有
    `isinstance` + `isVisible()` 还不够——别人留下的同类型卡同样是可见的，
    实测在污染下第一条用例会拿到遗留卡（`Esc` 打给它 ⇒ 本次请求没人回答，
    非确定性翻红：同一命令连跑两次 1 红 1 绿）。
    """
    return [
        widget
        for widget in QApplication.topLevelWidgets()
        if isinstance(widget, create_confirm.ScheduleConfirmDialog)
        and widget.isVisible()
        and widget not in exclude
    ]


def _card(**overrides) -> dict:
    card = {
        "title": "开会",
        "human_schedule": "一次性：周五 12:10",
        "next": [],
        "action": "提醒：该开会了",
        "tier": "纯提醒",
        "absent_policy": "暂存",
        "timeout_s": 40,
    }
    card.update(overrides)
    return card


def _presentation(**overrides) -> ConfirmPresentation:
    values = dict(
        request_id="req-parent",
        recipe_id="py_run_file",
        effective_tier=2,
        argv_display=("C:\\Python\\python.exe", "C:\\ws\\run.py"),
        cwd_role="workspace_root",
        timeout_s=60,
        title="t",
        risk_lines=("风险：会运行代码。",),
        tier_lines=("配方最低分级 L2",),
    )
    values.update(overrides)
    return ConfirmPresentation(**values)


# ---------------------------------------------------------------- 定时任务创建卡


def test_schedule_confirm_shows_with_a_qobject_parent(qt_app):
    """父窗不是 QWidget 时也必须建出卡：5s 的 `no_surface` 是功能阻断，不是"没有界面"。"""
    confirmer = create_confirm.QtScheduleConfirm(parent_provider=lambda: QObject())
    box: dict = {}

    def worker() -> None:
        started = time.monotonic()
        box["decision"] = confirmer.confirm(_card())
        box["elapsed"] = time.monotonic() - started

    before = frozenset(QApplication.topLevelWidgets())
    thread = _in_thread(worker)
    try:
        assert _pump(qt_app, lambda: bool(_schedule_dialogs(exclude=before))), (
            "QObject 父窗下确认卡没建出来")
        assert "decision" not in box, "卡已出现，worker 却已经先返回了"
        mine = _schedule_dialogs(exclude=before)
        assert len(mine) == 1, f"前置条件：本次只该建一张卡，实际 {len(mine)} 张"
        dialog = mine[0]
        assert dialog.parent() is None
        QTest.keyClick(dialog, Qt.Key.Key_Escape)  # Esc = 保留任务（拒绝）
        thread.join(10)
        assert box.get("decision") == create_confirm.DECISION_DENY
        assert box["elapsed"] < create_confirm._SHOW_TIMEOUT_S, (
            "走了「窗口建不出来」的 5s 超时路径"
        )
    finally:
        thread.join(5)
        for leftover in _schedule_dialogs(exclude=before):
            leftover.close()
            leftover.deleteLater()
        qt_app.processEvents()


def test_schedule_confirm_keeps_a_real_widget_parent(qt_app):
    """归一不许把正常父窗也丢掉：QWidget parent 仍要挂在它上面。"""
    parent = QWidget()
    confirmer = create_confirm.QtScheduleConfirm(parent_provider=lambda: parent)
    box: dict = {}

    def worker() -> None:
        box["decision"] = confirmer.confirm(_card())

    thread = _in_thread(worker)
    try:
        assert _pump(
            qt_app,
            lambda: bool(parent.findChildren(create_confirm.ScheduleConfirmDialog)),
        )
        dialog = parent.findChildren(create_confirm.ScheduleConfirmDialog)[0]
        assert dialog.parent() is parent
        assert dialog.windowTitle() == "创建定时任务"
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        thread.join(10)
        assert box.get("decision") == create_confirm.DECISION_DENY
    finally:
        parent.deleteLater()
        qt_app.processEvents()
        thread.join(5)


# ---------------------------------------------------------------- 受控执行确认框


def test_exec_confirm_shows_with_a_qobject_parent(qt_app):
    """同一族缺陷：`QtConfirmBroker(parent_provider=...)` 收到 QObject 时也必须建出卡。"""
    broker = exec_confirm.QtConfirmBroker(parent_provider=lambda: QObject())
    box: dict = {}

    def worker() -> None:
        started = time.monotonic()
        box["decision"] = broker.ask(
            _presentation(request_id="req-qobject"),
            request_digest="digest-parent",
            window=ConfirmDeadline(30.0),
            on_shown=lambda: box.__setitem__("shown", box.get("shown", 0) + 1),
        )
        box["elapsed"] = time.monotonic() - started

    thread = _in_thread(worker)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-qobject") is not None), (
            "QObject 父窗下执行确认卡没建出来"
        )
        dialog = broker.dialog_for("req-qobject")
        assert dialog.parentWidget() is None
        assert box.get("shown") == 1
        QTest.keyClick(dialog, Qt.Key.Key_Escape)  # Esc = 取消（绝不等于允许）
        thread.join(10)
        assert box.get("decision") is not None
        assert box["decision"].decision == DECISION_CANCELLED
        assert box["elapsed"] < exec_confirm._SHOW_TIMEOUT_S
    finally:
        broker.close("req-qobject", "cancelled")
        thread.join(5)


def test_exec_confirm_keeps_a_real_widget_parent(qt_app):
    parent = QWidget()
    broker = exec_confirm.QtConfirmBroker(parent_provider=lambda: parent)
    box: dict = {}

    def worker() -> None:
        box["decision"] = broker.ask(
            _presentation(request_id="req-widget"),
            request_digest="digest-parent",
            window=ConfirmDeadline(30.0),
            on_shown=lambda: None,
        )

    thread = _in_thread(worker)
    try:
        assert _pump(qt_app, lambda: broker.dialog_for("req-widget") is not None)
        assert broker.dialog_for("req-widget").parentWidget() is parent
        QTest.keyClick(broker.dialog_for("req-widget"), Qt.Key.Key_Escape)
        thread.join(10)
        assert box.get("decision") is not None
        assert box["decision"].decision == DECISION_CANCELLED
    finally:
        parent.deleteLater()
        broker.close("req-widget", "cancelled")
        thread.join(5)
