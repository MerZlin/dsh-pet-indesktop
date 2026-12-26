# -*- coding: utf-8 -*-
"""目标卡的线程边界：worker 帧里只许有纯数据 + 投递口，卡没了就丢弃并留一句。

现场（`pet/assistant/goal_conversation_card.py` 的 `_run` / `_dispatch_action`）：
`run_action(call, partial(self._deliver_loaded, 代次))` 交给工作线程的是**这张卡自己的
绑定方法** —— worker 帧因此成了这张 QWidget 的持有者。卡离开页面（`deleteLater` 删的是
C++ 对象）之后 Python 壳还挂在 worker 帧上，线程收尾时最后一次释放就发生在工作线程，
QWidget 的 C++ 析构随之落在那里（`pet/qt_delivery.py` 记的那族 `0xC0000005` /
`0xC0000374`）。

三条判据（`Event` / `join` / `sendPostedEvents`，不 sleep 赌时序）：

1. 卡在 GUI 线程上销毁之后，它的 Python 壳必须已经死掉——而 worker 仍卡在那次调用里；
2. worker 跑完（结果已经没有人接收）不许抛；
3. 这一次结局被丢弃，而且留下了记录（`offthread.deliver` 那一句）。
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from pet.assistant import offthread
from pet.assistant.ai_settings_entry import attest_identity_source
from pet.assistant.goal_conversation_card import GoalConversationCard
from tests.test_assistant_goal_conversation import GoalConnection, Owner

LOG_NAME = "pet.assistant.offthread"
WORKER_NAME = "assistant-background-action"
WHAT = "目标卡结局"
DROPPED = "接收方已经不在了"


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


class _SlowGoalConnection(GoalConnection):
    """`goal.list` 阻塞到测试放行：worker 因此真的停在一次调用中间。"""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def call(self, method, params):
        if method == "goal.list":
            self.entered.set()
            self.release.wait(15.0)
        return super().call(method, params)


class _SlowConversation:
    """`goal.resume`（加预算）阻塞到测试放行——走的是「动作」那条回执。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def resume(self, goal_id, **budget):
        self.entered.set()
        self.release.wait(15.0)
        return {"accepted": True}


def _card(connection):
    """无父的卡：C++ 归 Python 拥有（worker 线程握着它就是真崩，不只是泄漏）。"""
    owner = Owner()
    return GoalConversationCard(lambda: connection,
                                lambda link: attest_identity_source(owner, link))


def _start_passive_load(card, connection):
    card._load()
    return connection


def _start_budget_extend(card, connection):
    conversation = _SlowConversation()
    card._conversation = conversation
    card._link = connection
    amount = QLineEdit("3")
    card._dispatch("extend", "goal:x", "addContinuations", amount)
    return conversation


def _worker_since(before: set) -> threading.Thread:
    """这一次起的那根 worker（按"启动前的线程集合"差出来，不靠名字冒号数）。"""
    fresh = [thread for thread in threading.enumerate() if thread not in before]
    assert len(fresh) == 1, f"这一次应当只起一根 worker：{fresh}"
    assert fresh[0].name == WORKER_NAME, fresh[0]
    return fresh[0]


@pytest.mark.parametrize("start", [_start_passive_load, _start_budget_extend],
                         ids=["reload", "budget"])
def test_a_deleted_card_is_not_held_by_the_worker_and_its_result_is_dropped(
        qt_app, caplog, start):
    connection = _SlowGoalConnection()
    card = _card(connection)
    before = set(threading.enumerate())
    blocked_on = start(card, connection)
    assert blocked_on.entered.wait(15.0), "worker 没有进入那次调用"
    worker = _worker_since(before)

    try:
        shell = weakref.ref(card)
        card.deleteLater()
        QCoreApplication.sendPostedEvents(card, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(card) is False, "前置条件：卡的 C++ 对象应当已经销毁"
        del card
        gc.collect()
        assert shell() is None, (
            "卡在 GUI 线程上销毁之后 Python 壳仍被 worker 帧持有：线程收尾时最后一次释放会"
            "落在工作线程上，QWidget 就在非 GUI 线程里析构")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        # 红轮也不许把一根 worker 永远卡在这里：后面的用例还要数线程。
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            blocked_on.release.set()
            worker.join(20.0)
    assert not worker.is_alive(), "worker 没有收口"
    messages = [record.getMessage() for record in caplog.records]
    assert any(DROPPED in message and WHAT in message for message in messages), messages


def test_a_deleted_port_refuses_the_result_and_records_it(qt_app, caplog):
    """投递口这一层单独钉一次：属主（跳板）没了 → 返回 False 并留一句。"""
    port = offthread.ResultPort()
    post = port.port()
    port.deleteLater()
    QCoreApplication.sendPostedEvents(port, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(port) is False

    with caplog.at_level(logging.INFO, logger=LOG_NAME):
        assert offthread.deliver(post, ("payload",), what="测试结局") is False
    messages = [record.getMessage() for record in caplog.records]
    assert any(DROPPED in message and "测试结局" in message for message in messages), messages
