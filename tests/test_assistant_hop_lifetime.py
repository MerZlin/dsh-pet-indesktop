# -*- coding: utf-8 -*-
"""结局落点（跳板）的**所有权**：强引用归 GUI 侧，worker 帧里不许有 QObject。

终审（Astra）指出的顺序没有被旧用例覆盖：`pet/assistant/task_tree_view.py` 的
`_ResultHop` 是面板的孩子，worker 手里的投递闭包（`qt_delivery.channel`）却**强持有**
它的 Python wrapper。面板先销毁、worker 后收口，于是 wrapper 的最后一次释放落在
worker 线程上——C++ 对象虽然已经不在了，但"最后一次释放发生在哪个线程"正是
`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374` 的判据。

三条判据（`Event` / `join` / `sendPostedEvents`，不 sleep）：

1. 面板在 GUI 线程上销毁之后，跳板的 Python wrapper 必须已经死掉——而 worker 仍卡在
   一次调用里；释放发生在 GUI 线程（弱引用回调记下的是哪根线程）；
2. 投递口这一层拒绝控件属主（`qt_delivery.channel`）：控件绝不会被交回 worker 线程；
3. `goal_action_history.bind` 交出去的 `run` 闭包不许经 `self.panel` 抓住面板。
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import types
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget

from pet import qt_delivery
from pet.assistant import goal_action_history, offthread
from pet.assistant import harness_lane as lane_mod
from tests.test_assistant_task_tree_row_lifetime import (
    WAIT_S,
    TASK,
    _excepthook,
    _panel,
    _resume_mod,
    _resume_receipt,
    _threads,
    _view,
)

LOG_NAME = "pet.assistant.offthread"
WORKER_NAME = "assistant-subtask-resume"


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _gate_resumer():
    """一根停在通道里的 `task.resume`：`entered` 之后再放行才回来。"""
    resume = _resume_mod()
    entered, gate = threading.Event(), threading.Event()

    def resumer(task_id):
        entered.set()
        if not gate.wait(WAIT_S):
            raise RuntimeError("这道屏障没有被放行")
        return resume.outcome_from_receipt(task_id, _resume_receipt(task_id))

    return resumer, entered, gate


# --------------------------------------------------------------- 跳板的所有权
def test_the_hop_wrapper_is_freed_on_the_gui_side_while_the_worker_still_runs(caplog):
    """面板先死、worker 后收口：跳板的 wrapper 必须在 GUI 线程放手，结局丢弃并留一句。

    旧实现的红点：`panel._hop`（`_ResultHop`）被 worker 手里的投递闭包强持有，
    面板销毁 + `del` + `gc.collect()` 之后弱引用仍旧活着——最后一次释放只能等 worker
    收口，也就是发生在非 GUI 线程上。
    """
    _qapp()
    resumer, entered, gate = _gate_resumer()
    host, panel, widget = _panel(
        on_resume=resumer,
        resume_verdict=lambda row: _resume_mod().verdict(row, parent_turn_live=True))
    hop = panel._hop
    gui_thread = threading.current_thread().name
    released: list = []
    ref = weakref.ref(hop, lambda _wr: released.append(threading.current_thread().name))
    before = _threads(WORKER_NAME)

    widget.request_resume()
    assert entered.wait(WAIT_S), "工作线程没有进续跑通道"
    started = _threads(WORKER_NAME) - before
    assert len(started) == 1, f"续跑线程没有停在通道里：{sorted(t.name for t in started)}"

    caught = _excepthook()
    satisfied = False
    try:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            host.deleteLater()
            QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)
            assert shiboken6.isValid(panel) is False, "前置条件：面板的 C++ 对象应当已经销毁"
            assert shiboken6.isValid(hop) is False, "前置条件：跳板的 C++ 对象应当已经销毁"
            del panel, host, widget, hop
            gc.collect()

            assert ref() is None, (
                "跳板的 Python wrapper 还被 worker 帧持有（投递闭包强持有属主）：面板销毁之后"
                "它只能等到线程收尾才放手，C++/wrapper 的析构就落在非 GUI 线程上")
            assert released == [gui_thread], (
                f"跳板不是在 GUI 线程上放手的（释放发生在 {released}）：worker 线程收尾时"
                "释放 wrapper 正是那族堆腐蚀的形状")
            assert all(thread.is_alive() for thread in started), (
                "前置条件：worker 此时仍应在跑（否则证明不了是 GUI 侧先放手）")
            satisfied = True

            gate.set()
            for thread in started:
                thread.join(WAIT_S)
    finally:
        threading.excepthook = threading.__excepthook__
        if not satisfied:                    # 红轮也不许把 worker 永远卡在这里
            gate.set()
            for thread in started:
                thread.join(WAIT_S)

    assert not any(thread.is_alive() for thread in started), "续跑线程没有收口"
    assert caught == [], f"worker 在已销毁的对象上碰了 Qt：{caught}"
    messages = [record.getMessage() for record in caplog.records]
    assert any("子任务结局" in message and "结果丢弃" in message for message in messages), (
        f"这一次结局被丢弃了却没有留下记录：{messages}")


# --------------------------------------------------------------- 投递口的属主
def test_a_widget_may_not_own_a_delivery_channel():
    """控件绝不许当投递口属主：投递闭包会持有属主，属主是控件就等于把它交回 worker。"""
    _qapp()
    host = QWidget()
    with pytest.raises(TypeError) as refusal:
        qt_delivery.channel(host, "destroyed")
    assert "控件" in str(refusal.value), refusal.value
    assert "ResultPort" in str(refusal.value), refusal.value

    # 普通 QObject（跳板）照旧放行：拒绝面只针对控件。
    port = offthread.ResultPort()
    try:
        assert callable(qt_delivery.channel(port, "posted"))
        assert callable(port.port())
    finally:
        port.deleteLater()
        QCoreApplication.sendPostedEvents(port, QEvent.Type.DeferredDelete)


# --------------------------------------------- lane 侧跳板的父宿主与析构线程
def _close_lane_now(panel, lane) -> None:
    """关窗（`close_lane` 的形状）：跳板没有下一帧时应收回到 GUI 线程的删除队列。"""
    panel.config = {}                       # `close()` 只读这一个键判"关窗继续跑"
    lane.close()


def test_the_lane_relays_hang_off_the_gui_host_and_die_in_the_gui_thread():
    """`_Hop` / `BackgroundBridge` 必须有 GUI 侧的父宿主，并在收口时由 GUI 线程删除。

    旧实现两者都无父：`_Hop` 与 lane 互为引用环、`BackgroundBridge` 与它的
    `ResultPort` 互为引用环，环只能由 GC 收——GC 在哪根线程跑，QObject 的 C++ 析构
    就在哪根线程落。

    父宿主不能是面板：面板会先于迟到终态消失（消费线程关窗后才收口），而那条终态必须
    仍然送到 lane（`test_assistant_harness_delivery_notify` 的迟到终态用例）。所以父宿主
    是 GUI 线程上的应用对象，lane 在"不会再有下一帧"时 `deleteLater()` 收回它。
    """
    app = _qapp()
    gui = threading.current_thread().name
    base_reach = len(offthread._REACH)
    panel = QWidget()
    lane = lane_mod.HarnessLane(panel)
    hop = lane._hop_instance()
    bridge = lane._background_hop()
    port = bridge._hop

    assert hop.parent() is app, "_Hop 的父宿主不是 GUI 线程上的应用对象：析构又要由 GC 决定"
    assert bridge.parent() is app, "BackgroundBridge 的父宿主不是 GUI 线程上的应用对象"
    assert port.parent() is bridge, "ResultPort 应当仍然挂在 bridge 下（C++ 生命随父）"
    assert hop.parent() is not panel and bridge.parent() is not panel, (
        "父宿主不许是面板：关窗之后仍要能投递迟到终态")

    destroyed: dict = {}
    for name, obj in (("hop", hop), ("bridge", bridge), ("port", port)):
        obj.destroyed.connect(
            lambda *_args, name=name: destroyed.setdefault(name, []).append(
                threading.current_thread().name))

    _close_lane_now(panel, lane)
    QCoreApplication.sendPostedEvents(hop, QEvent.Type.DeferredDelete)
    QCoreApplication.sendPostedEvents(bridge, QEvent.Type.DeferredDelete)
    assert destroyed == {
        "hop": [gui], "bridge": [gui], "port": [gui],
    }, f"跳板不是由 GUI 线程析构的：{destroyed}"
    assert len(offthread._REACH) == base_reach, (
        f"ResultPort 的登记没有随桥一起摘掉：{len(offthread._REACH)} != {base_reach}")

    del lane, hop, bridge, port, panel
    gc.collect()


def test_a_worker_holding_the_hop_delivery_channel_cannot_decide_when_the_hop_dies():
    """worker 帧里那份投递闭包（真实回合消费线程的形状）不许成为最后一个持有者。

    旧实现：`channel(hop, …)` 强持有无父的 `_Hop`。关窗之后 hop 的 C++ 对象还活着，
    直到 worker 收口才析构——析构落在 worker 线程上，正是那族堆腐蚀的形状。
    修后：关窗把 hop 交回 GUI 线程 `deleteLater()`，worker 那一份只是迟到投递（返回 False）。
    """
    _qapp()
    gui = threading.current_thread().name
    panel = QWidget()
    lane = lane_mod.HarnessLane(panel)
    hop = lane._hop_instance()
    post = qt_delivery.channel(hop, "changed")     # worker 帧里那一份
    destroyed_on: list = []
    hop.destroyed.connect(lambda *_a: destroyed_on.append(threading.current_thread().name))

    entered, gate = threading.Event(), threading.Event()
    outcome: dict = {}

    def worker() -> None:
        entered.set()
        if not gate.wait(WAIT_S):
            outcome["posted"] = "屏障没有被放行"
            return
        outcome["posted"] = post(object())          # 属主已销毁 → 丢弃

    thread = threading.Thread(target=worker, name="harness-hop-holder", daemon=True)
    thread.start()
    assert entered.wait(WAIT_S), "worker 没有拿着投递口停下来"

    _close_lane_now(panel, lane)
    QCoreApplication.sendPostedEvents(hop, QEvent.Type.DeferredDelete)
    assert destroyed_on == [gui], (
        f"hop 的析构没有发生在 GUI 线程（{destroyed_on}）：worker 手里的投递闭包成了"
        "最后一个持有者")

    gate.set()
    thread.join(WAIT_S)
    assert not thread.is_alive(), "worker 没有收口"
    assert outcome["posted"] is False, f"投给已销毁属主的口不许假装成功：{outcome}"


# --------------------------------------------------------------- 目标操作的留痕
class _StubPanel:
    """`GoalActionHistory` 只用到面板的 `config.dir` 与（可缺的）`_harness_lane`。"""

    def __init__(self, root) -> None:
        self.config = types.SimpleNamespace(dir=str(root))


def _goal():
    return types.SimpleNamespace(goal_id="goal:1", revision=3, objective="把报告写完")


def test_the_bound_goal_action_does_not_keep_the_panel_alive(tmp_path):
    """`bind` 交出去的 `run` 在 worker 线程里跑：它不许经 `self` 摸到面板。

    旧实现的红点：`run` 闭包捕获 `self`（`GoalActionHistory`），而它握着 `self.panel`；
    worker 帧因此**间接**持有那枚控件，面板被销毁之后 wrapper 的最后一次释放就落在
    worker 线程上——和跳板是同一条路。
    """
    identity = {"profileId": "p", "backendId": "b",
                "sessionId": "s", "branchId": "br"}
    panel = _StubPanel(tmp_path)
    history = goal_action_history.GoalActionHistory(panel)
    calls: list = []

    def call():
        calls.append(True)
        return True

    run = history.bind(call, identity, "stop", _goal(), ())
    ref = weakref.ref(panel)
    del history, panel
    gc.collect()
    assert ref() is None, (
        "`bind` 的 run 闭包经 self.panel 抓住了面板：worker 线程收尾时会替 GUI 线程"
        "释放这枚控件")
    assert run() is not None and calls == [True], "留痕这一下没有真的跑"
    written = list((tmp_path / "harness" / "goal-actions").glob("*.json"))
    assert written, "留痕没有写盘：收窄所有权不该把记账一起丢掉"
