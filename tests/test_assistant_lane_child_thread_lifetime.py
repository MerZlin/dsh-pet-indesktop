# -*- coding: utf-8 -*-
"""接线层递给子任务视图的三个 worker 口：worker 帧里**没有**接线层，也没有面板。

上一轮（`tests/test_assistant_hop_lifetime.py`）把"投递口"收口了，残留的另一条路在这里：
`harness_lane` 曾把 `self._on_child_cancel` / `self._read_child_task` /
`self._on_child_resume` 三个**绑定方法**交给 `SubtaskPanel`，行的三根工作线程闭包捕获的
就是它们——绑定方法持有接线层，而 `HarnessLane.panel` 是那枚 QWidget。面板先销毁、
worker 后收口时，面板 wrapper 的最后一次释放就落在非 GUI 线程上
（`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

现在的形状：视图拿到的是**计划器**（`_ChildWorkerPlan`），面板在 GUI 线程调
`plan(task_id)`，worker 只拿到 `functools.partial(模块级函数, 客户端, 身份, 回合…)`——
一份纯数据；结局照旧经 `offthread.ResultPort` 投回并按 child id 找回那一行。

三条判据（`Event` / `join` / `sendPostedEvents`，不 sleep）：

1. worker 卡在 RPC 里时销毁面板：接线层与面板的 weakref 都断，释放发生在 GUI 线程；
2. worker 里没有一次 Qt 调用落到已销毁的控件上（`threading.excepthook`）；
3. 这次结局不是静默消失：`offthread.deliver` 记一句「结果丢弃」。
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import types
import weakref
from functools import partial

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from tests.test_assistant_task_tree import (  # noqa: E402
    _Turn, _fake_panel, _lane, _spawn,
)
from tests.test_assistant_task_tree_row_lifetime import (  # noqa: E402
    WAIT_S, TASK, _excepthook, _qapp, _threads, _view,
)

LOG_NAME = "pet.assistant.offthread"


def _lane_for(client):
    """一块假面板 + 一条真接线；`assistant()` 由替身回答（不建真连接）。"""
    panel, _body, _layout = _fake_panel()
    lane = _lane(panel)
    lane.turn = _Turn("turn:t1", "identity")
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: client)
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(_spawn(),), turn_id="turn:t1", is_terminal=False))
    return panel, lane, lane._task_tree.row_widgets()[0]


def _watch(lane, panel):
    """两个 weakref（带释放线程名）——**调用方**负责 `del` + `gc.collect()`。"""
    released: list = []
    lane_ref = weakref.ref(lane, lambda _wr: released.append(threading.current_thread().name))
    panel_ref = weakref.ref(panel, lambda _wr: released.append(threading.current_thread().name))
    return lane_ref, panel_ref, released, threading.current_thread().name


def _destroy_now(panel) -> None:
    """按产品里的真次序销毁宿主：`deleteLater` → 定向派发 `DeferredDelete`。"""
    from PySide6.QtCore import QCoreApplication, QEvent
    import shiboken6

    panel.deleteLater()
    QCoreApplication.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(panel) is False, "前置条件：面板的 C++ 对象应当已经销毁"


def _join(threads) -> None:
    for thread in threads:
        thread.join(WAIT_S)
    assert not any(thread.is_alive() for thread in threads), "工作线程没有收口"


# --------------------------------------------------------------- 「停止这一个」
def test_a_child_stop_in_flight_does_not_hold_the_lane_or_the_panel(caplog):
    """worker 卡在 `task.cancel` 里时销毁面板：接线层不许被它握着。

    旧实现的红点：`SubtaskPanel` 拿到的 `on_cancel` 是 `lane._on_child_cancel`（绑定
    方法），行的 `work()` 闭包捕获它 ⇒ worker 帧 → 接线层 → 面板；面板销毁之后
    接线层与面板的 wrapper 都只能等线程收尾才放手（在 GUI 线程之外释放）。
    """
    _qapp()
    entered, gate = threading.Event(), threading.Event()
    stopped: list = []

    class _Client:
        def cancel_child(self, identity, task_id, **kwargs):
            stopped.append((identity, task_id, kwargs))
            entered.set()
            if not gate.wait(WAIT_S):
                raise RuntimeError("这道屏障没有被放行")
            return types.SimpleNamespace(
                task_id=task_id, accepted=True, reason="cancel_requested", phase="settled",
                phase_before="running", settled=True, drained=True, quiescent=True,
                processes_still_running=(), note="")

    panel, lane, widget = _lane_for(_Client())
    before = _threads(_view().CANCEL_THREAD_NAME)

    widget.request_cancel()
    assert entered.wait(WAIT_S), "工作线程没有进停止通道"
    assert stopped and stopped[0][0] == "identity" and stopped[0][2].get("turn_id") == "turn:t1", (
        "读身份与原父回合必须由 GUI 侧定格后交给线程（纯数据），不许线程自己去问接线层",
        stopped)
    started = _threads(_view().CANCEL_THREAD_NAME) - before
    assert len(started) == 1, f"停止线程没有停在通道里：{sorted(t.name for t in started)}"

    caught = _excepthook()
    try:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            lane_ref, panel_ref, released, gui_thread = _watch(lane, panel)
            _destroy_now(panel)
            del panel, lane, widget
            gc.collect()
            assert lane_ref() is None, (
                "接线层还被工作线程握着（worker 帧里有绑定方法）：面板销毁之后它的最后一次释放"
                "发生在非 GUI 线程上，正是那族堆腐蚀的形状")
            assert panel_ref() is None, "面板 wrapper 也被工作线程间接握着"
            assert released == [gui_thread, gui_thread], (
                f"释放没有发生在 GUI 线程：{released}")
            assert all(thread.is_alive() for thread in started), (
                "前置条件：worker 此时仍应在跑（否则证明不了是 GUI 侧先放手）")

            gate.set()
            _join(started)
    finally:
        threading.excepthook = threading.__excepthook__
        gate.set()
        _join(started)

    assert caught == [], f"worker 在已销毁的对象上碰了 Qt：{caught}"
    messages = [record.getMessage() for record in caplog.records]
    assert any("子任务结局" in message and "结果丢弃" in message for message in messages), (
        f"这一次结局被丢弃了却没有留下记录：{messages}")


# --------------------------------------------------------------- 展开读 child
def test_a_child_read_in_flight_does_not_hold_the_lane_or_the_panel():
    """同一形状的第二处：展开一行时的 `task.read` 也在工作线程里跑。"""
    _qapp()
    entered, gate = threading.Event(), threading.Event()
    asked: list = []

    class _Client:
        def read_child(self, identity, task_id, **kwargs):
            asked.append((identity, task_id, kwargs))
            entered.set()
            if not gate.wait(WAIT_S):
                raise RuntimeError("这道屏障没有被放行")
            raise RuntimeError("连接断了（这一次不打算落到行上）")

    panel, lane, widget = _lane_for(_Client())
    before = _threads(_view().READ_THREAD_NAME)

    widget.toggle()
    assert entered.wait(WAIT_S), "工作线程没有进读取通道"
    assert asked and asked[0][0] == "identity" and asked[0][2].get("turn_id") == "turn:t1", asked
    started = _threads(_view().READ_THREAD_NAME) - before
    assert len(started) == 1, f"读取线程没有停在通道里：{sorted(t.name for t in started)}"

    caught = _excepthook()
    try:
        lane_ref, panel_ref, _released, _gui = _watch(lane, panel)
        _destroy_now(panel)
        del panel, lane, widget
        gc.collect()
        assert lane_ref() is None, "worker 帧还握着接线层（读通道传的是绑定方法）"
        assert panel_ref() is None, "面板 wrapper 也被工作线程间接握着"
        gate.set()
        _join(started)
    finally:
        threading.excepthook = threading.__excepthook__
        gate.set()
        _join(started)

    assert caught == [], f"worker 在已销毁的对象上碰了 Qt：{caught}"


# --------------------------------------------------------------- 结构：计划器
def test_the_view_gets_planners_and_every_worker_call_is_a_module_level_partial():
    """结构判据：视图拿的是计划器，worker 拿到的是"模块级函数 + 纯数据"。

    旧实现的红点在第一行：那时交给视图的是 `lane._on_child_cancel` 这类**绑定方法**
    （可调用、且持有接线层），worker 帧因此是接线层（→ 面板）的持有者。
    """
    from pet.assistant import harness_lane as lane_mod

    _qapp()
    panel, lane, widget = _lane_for(object())
    try:
        for channel in (lane._child_read_channel, lane._child_cancel_channel,
                        lane._child_resume_channel):
            assert not callable(channel), (
                "计划器不许是 callable：哪一处漏了 `plan`，worker 就会直接跑到接线层")
            plan = channel.plan(TASK)
            assert isinstance(plan, partial), plan
            assert plan.func.__module__ == lane_mod.__name__, plan.func
            assert not any(isinstance(arg, lane_mod.HarnessLane) for arg in plan.args), plan.args
            assert not any(isinstance(arg, types.MethodType) for arg in plan.args), plan.args

        assert widget._canceller is lane._child_cancel_channel
        assert widget._child_reader is lane._child_read_channel
        assert widget._resumer is lane._child_resume_channel
    finally:
        panel.deleteLater()
