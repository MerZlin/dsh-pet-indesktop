# -*- coding: utf-8 -*-
"""面板新建任务的线程边界：工作线程不许持有面板，回音没有接收方就丢弃。

现场（`SHARD4-CRASH-20261211.md` §3/§4）：`SchedulerPanel._submit_new_task` 的线程闭包
抓着面板本身（`QDialog`）。面板被 `deleteLater` 销毁之后，闭包仍握着它的 Python 壳，
`threading.Thread.run` 收尾的 `del self._target, self._args, self._kwargs` 就在
`scheduler-create` 线程上放手 —— QWidget 的 C++ 析构因此落在非 GUI 线程上
（`pet/qt_delivery.py` 记的那族堆腐蚀；单文件 25 轮 6 次 `0xC0000005` / `0xC0000374`，
崩点一致落在 `tests/test_scheduler_panel.py` 的用例边界）。

这里把那条纪律变成两条确定性断言（不 sleep、不赌时序）：

1. 面板销毁后，工作线程里不许还有人握着它——弱引用必须已经死了；
2. 回音回来时面板已经不在，这一次结果安全丢弃并留下一条记录（不许静默，也不许碰控件）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref
from datetime import timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pet.scheduler import new_task
from pet.scheduler.panel import SchedulerPanel
from tests.scheduler_harness import Harness

#: 产品侧那根线程的名字（`panel._submit_new_task`）：用例按它找线程，不靠"唯一新线程"猜。
WORKER_NAME = "scheduler-create"


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """与 `tests/test_scheduler_panel.py` 同一条收口：停表 + join worker。"""
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


class _GatedConfirmer:
    """确认卡替身：进卡 / 放行都由用例决定（事件同步，不猜时序）。

    真实确认面也是在 worker 线程里等用户点（`create_confirm.QtScheduleConfirm`）。
    两道 `Event` 把"worker 正卡在 `create_task` 里"变成确定事实：面板销毁发生在
    worker 在飞期间，而不是"大概同时在跑"。
    """

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.released = threading.Event()
        self.cards: list = []

    def confirm(self, card: dict) -> str:
        self.cards.append(dict(card))
        self.entered.set()
        if not self.released.wait(10.0):
            raise AssertionError("用例没有放行确认卡")
        return "allow"


def _pump_until(predicate, timeout_s: float = 5.0) -> bool:
    """泵事件直到条件成立（跨线程那一段靠它推进，不用固定 sleep）。"""
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        if predicate():
            return True
        QTest.qWait(10)
    return bool(predicate())


def _worker_thread() -> threading.Thread | None:
    return next((t for t in threading.enumerate() if t.name == WORKER_NAME), None)


def test_a_result_without_a_receiver_is_dropped_and_the_worker_never_holds_the_panel(
    qt_app, tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="pet.scheduler.panel")
    gate = _GatedConfirmer()
    harness = Harness(tmp_path, confirmer=gate)
    panel = SchedulerPanel(harness.service)
    gone = weakref.ref(panel)
    draft = new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))

    panel._submit_new_task(draft)  # noqa: SLF001 - 面板「新建」按钮的处理器
    assert gate.entered.wait(10.0), "worker 没有走进 create_task（前置条件不成立）"
    worker = _worker_thread()
    assert worker is not None, f"前置条件：`{WORKER_NAME}` 线程应当正卡在确认卡上"

    # 与 `tests/conftest.py::_close_qt_top_level_widgets` 同一收口顺序：
    # deleteLater → 对这个对象定向派发 DeferredDelete（不碰共享队列）。
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(panel) is False, "前置条件：面板的 C++ 对象应当已经销毁"
    del panel

    try:
        assert _pump_until(lambda: gone() is None, 5.0), (
            "面板销毁后 worker 线程仍握着它：最后一次 Python 释放会落在 "
            f"`{WORKER_NAME}` 线程上，QWidget 就在非 GUI 线程里析构"
        )
    finally:
        gate.released.set()
        assert _pump_until(lambda: not worker.is_alive(), 20.0), "放行之后 worker 没有收口"

    assert harness.service.tasks(), "前置条件：任务本身应当已经建成（只是回音没有接收方）"
    notes = [record.getMessage() for record in caplog.records
             if record.name == "pet.scheduler.panel"]
    assert any("没有接收方" in note for note in notes), f"丢弃没有留下记录：{notes}"
    assert gone() is None, "收口之后也不许把面板留下来"


def test_a_receipt_refresh_never_reads_in_the_emitters_stack(qt_app, tmp_path, monkeypatch):
    """`receipt_status_changed` → 刷回执行：读数不在发射者的调用栈里，也不在 GUI 线程上。

    原来那一格是 `connect(self._refresh_receipts)`：信号从谁那儿发，`receipt_delivery_facts()`
    就在谁的调用栈里同步跑一遍（面板是 GUI 线程的通知者，于是那次读数直接卡住一帧）。
    判据三条：① `emit()` 立刻返回；② 读在飞时事件循环还在跳（心跳 ≥ 1 拍）；
    ③ 读发生在工作线程上，回音经跳板回 GUI 线程才落标签。
    """
    from PySide6.QtCore import QTimer

    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)
    gui = threading.get_ident()
    idents: list = []
    entered = threading.Event()
    release = threading.Event()
    facts = {"pending": 3, "gap": False, "projection_full": False,
             "projection_full_unattributed": False, "backpressure": False}

    def gated():
        idents.append(threading.get_ident())
        entered.set()
        release.wait(5.0)
        return dict(facts)

    monkeypatch.setattr(harness.service, "receipt_delivery_facts", gated)
    ticks: list = []
    heartbeat = QTimer()
    heartbeat.setInterval(10)
    heartbeat.timeout.connect(lambda: ticks.append(1))
    heartbeat.start()
    try:
        started = time.monotonic()
        harness.service.receipt_status_changed.emit()
        elapsed = time.monotonic() - started
        assert elapsed < 0.2, f"信号在发射者的调用栈里同步读了（卡了 {elapsed:.2f}s）"
        assert _pump_until(entered.is_set, 5.0), "工作线程没有开始读回执状态"
        _pump_until(lambda: False, 0.25)
        assert ticks, "读在飞的时候事件循环没有被推进：GUI 线程被占住了"
        assert idents and all(worker != gui for worker in idents), idents
        release.set()
        assert _pump_until(lambda: "3 条定时回执待同步" in panel.receipt_status.text(), 5.0), (
            panel.receipt_status.text())
        assert QThread.currentThread() is qt_app.thread(), "回音必须在 GUI 线程落地"
    finally:
        release.set()
        heartbeat.stop()
        panel.close()


def test_a_live_panel_receives_the_creation_on_the_gui_thread(qt_app, tmp_path, monkeypatch):
    """方向验证：回音仍然在 GUI 线程落地，且真的走跳板（不是 worker 直接调控件）。"""
    seen: list = []
    original = SchedulerPanel._on_created

    def _observed(self, task_id, code):
        seen.append((QThread.currentThread() is qt_app.thread(), task_id, code))
        return original(self, task_id, code)

    monkeypatch.setattr(SchedulerPanel, "_on_created", _observed)
    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)

    panel._submit_new_task(  # noqa: SLF001
        new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))
    )

    assert _pump_until(lambda: bool(seen), 10.0), "面板没有收到创建结果"
    on_gui_thread, task_id, code = seen[0]
    assert on_gui_thread is True, "创建结果必须在 GUI 线程落地"
    assert code == "", f"创建应当成功：task={task_id!r} code={code!r}"
    assert task_id
    assert panel.table.rowCount() == 1
    panel.close()
