# -*- coding: utf-8 -*-
"""行被摘掉之后迟到的结局：工作线程不携带控件，结局按 child id 找回**当前**那一行。

病灶（静态审计 + 全量门实测）：`SubtaskRow.request_resume` / `request_cancel` /
`_dispatch_child_read` / `SubtaskPanel.stop_all` 把控件闭包进工作线程；而
`SubtaskPanel.show_rows` 摘掉旧行时是 `setParent(None)` + `deleteLater()`
（旧子任务树视图 `show_rows`，该视图模块已随旧面板死栈退役）。两边一撞就是这一族：

1. 行被摘成无父顶层之后，**Python 侧就是它的唯一持有者**；
2. 闭包手里的恰好是最后一份引用 ⇒ 工作线程收尾时把 C++ 控件析构在**非 GUI 线程**上；
3. `pet/qt_delivery.py` 记的那族 `0xC0000374` 堆腐蚀正是这个形状（Qt 的排队事件表里
   留下一个已删除的接收方，下一次派发就是 access violation）。

这一组用例不点任何按钮，直接调 `request_resume` / `request_cancel` / 展开读；同步只靠
**真屏障**（`threading.Event` + 线程 `join`），没有一处"睡一会儿应该就好了"。

断言三件事：
* 行被摘掉、`deleteLater` 派发之后，**工作线程手里不再有这一行**（`weakref` 立刻断）；
* 工作线程里没有一次 Qt 调用落到已销毁的控件上（`threading.excepthook`）；
* 这次结局不是静默消失：面板按 child id 找不到行，记一句「那一行已经不在了」。
"""

from __future__ import annotations

import gc
import os
import threading
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

_APP: list = []

#: 屏障预算（CI runner 比本机慢数倍；等不到就是这条用例的事，不放行）。
WAIT_S = 20.0
TASK = "task:7-0001"
TURN = "turn:w79"


def _qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


def _row(status: str = "committed", task_id: str = TASK):
    from pet.assistant import task_tree

    return task_tree.ChildRow(
        task_id=task_id,
        status=status,
        role_id="executor",
        role_name="力工肥鱼",
        role_kind="executor",
        detail_key="op-1",
    )


def _resume_receipt(task_id: str = TASK):
    from pet.harness_client import client as client_mod

    return client_mod.TaskResumeResult.from_wire({
        "kind": "taskResume",
        "taskId": task_id,
        "parentTurnId": TURN,
        "childSessionId": "session:parent::child",
        "status": "running",
        "queued": False,
    })


def _threads(name: str) -> set:
    return {thread for thread in threading.enumerate()
            if thread.name.startswith(name) and thread.is_alive()}


def _drop(panel, widget) -> None:
    """按产品里的真次序拆掉这一行：摘除 → 派发 `deleteLater` → 丢掉最后一份 Python 引用。

    次序照 `SubtaskPanel.show_rows` 与 `tests/conftest.py` 的 teardown：`deleteLater` 用
    定向 `sendPostedEvents` 派发（不碰共享的全局队列），然后才 `del`。
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    panel.show_rows((), refs={}, parent_terminal=False)
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)


def _excepthook():
    """抓工作线程里抛出的一切异常（任何 Qt 调用落到死控件上都会抛 `RuntimeError`）。"""
    caught: list = []
    threading.excepthook = caught.append
    return caught


# --------------------------------------------------------------- 实时进度（订阅回调线程）
class _LiveSubscription:
    """假的实时订阅口：**退订之后仍然握着回调**（真客户端的退订不保证当场放手）。"""

    def __init__(self) -> None:
        self.callbacks: list = []
        self.unsubscribed = 0

    def __call__(self, view, on_text):
        self.callbacks.append(on_text)

        def teardown() -> None:
            self.unsubscribed += 1

        return teardown


def _identity_view():
    """`task.read` 的答案：带 child 自己的身份（有身份才会订阅实时进度）。"""
    import types

    return types.SimpleNamespace(
        tool_calls=(), tool_calls_known=True, tool_time_spent_ms=0,
        tool_calls_truncated=False, child_identity=("session:child", "branch:child"))


def _expand_and_wait_for_read(widget, live) -> None:
    """展开这一行，真等到 `task.read` 的回音落地、订阅也订上（不猜时序）。

    只有回音落地那一刻订阅才必然成立：`child_view()` 的答案是工作线程 `settle` 的，
    它可能比 GUI 侧那次投递更早可见，所以"订阅上了"不能当成"回音到了"的判据。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(int(WAIT_S * 1000))

    landed: list = []

    def stop(*_args) -> None:
        landed.append(True)
        loop.quit()

    # 行自己那个槽先跑（订阅就在它后面订上），再轮到这一条监听。
    widget.childReadResolved.connect(stop)
    try:
        widget.toggle()
        if not landed:
            loop.exec()
    finally:
        timer.stop()
        widget.childReadResolved.disconnect(stop)
    assert landed, "读回音没有落地：这一条用例的前提没成立"
    assert live.callbacks, "展开之后没有订阅上：这一条用例的前提没成立"


def _run_in_thread(callback, *args) -> None:
    """在一根**真线程**里调用订阅回调（订阅回调线程是客户端读线程，不是 GUI 线程）。"""
    thread = threading.Thread(target=callback, args=args, name="live-callback-probe")
    thread.start()
    thread.join(WAIT_S)
    assert not thread.is_alive(), "订阅回调线程没有收口"


if __name__ == "__main__":  # pragma: no cover - 手动跑时看得清是哪一条
    raise SystemExit(pytest.main([__file__, "-v"]))
