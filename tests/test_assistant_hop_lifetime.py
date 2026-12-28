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
from tests.test_assistant_task_tree_row_lifetime import WAIT_S, TASK, _excepthook, _resume_receipt, _threads

LOG_NAME = "pet.assistant.offthread"
WORKER_NAME = "assistant-subtask-resume"


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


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
