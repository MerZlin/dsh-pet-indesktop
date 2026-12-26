# -*- coding: utf-8 -*-
"""行被摘掉之后迟到的结局：工作线程不携带控件，结局按 child id 找回**当前**那一行。

病灶（静态审计 + 全量门实测）：`SubtaskRow.request_resume` / `request_cancel` /
`_dispatch_child_read` / `SubtaskPanel.stop_all` 把控件闭包进工作线程；而
`SubtaskPanel.show_rows` 摘掉旧行时是 `setParent(None)` + `deleteLater()`
（`pet/assistant/task_tree_view.py:1269-1275`）。两边一撞就是这一族：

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


def _view():
    from pet.assistant import task_tree_view

    return task_tree_view


def _resume_mod():
    from pet.assistant import task_resume

    return task_resume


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


def _panel(**kwargs):
    """一块只画一条 `committed` 行的面板；宿主是一个裸 `QWidget`（不是顶层窗口）。"""
    from PySide6.QtWidgets import QWidget

    _qapp()
    host = QWidget()                     # 留着：宿主一死，它名下的面板与行就跟着销毁
    panel = _view().SubtaskPanel(host, **kwargs)
    panel.show_rows([_row()], refs={}, parent_terminal=False)
    return host, panel, panel.row_widgets()[0]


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


class _DropBarrier:
    """**先挂屏障再放行**：收满一次 `resultDropped`（或超时）才返回（真事件循环，不猜时序）。

    结局是排队信号送回来的，只有事件循环转起来才落地；`thread.join` 只证明工作线程
    收口了，证明不了 GUI 侧收到它。
    """

    def __init__(self, panel) -> None:
        from PySide6.QtCore import QEventLoop, QTimer

        self._panel = panel
        self._received: list = []
        self._loop = QEventLoop()
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._loop.quit)
        self._timer.start(int(WAIT_S * 1000))
        panel.resultDropped.connect(self._on_text)

    def _on_text(self, text: str = "") -> None:
        self._received.append(text)
        self._loop.quit()

    def wait(self) -> list:
        try:
            if not self._received:
                self._loop.exec()
        finally:
            self._timer.stop()
            self._panel.resultDropped.disconnect(self._on_text)
        assert self._received, "那一行已经不在了，结局却被静默吞掉：面板一句话都没说"
        return self._received


# --------------------------------------------------------------- 「继续这条」
def test_a_resume_that_lands_after_its_row_was_dropped_is_discarded_not_drawn():
    """点过「继续这条」之后那一行被摘掉：结局回来时**不许**还有控件握在工作线程里。

    旧实现的红点在第 `assert ref() is None` 那一条：闭包 `work()` 捕获的是这一行
    （`self.resumeResolved.emit(outcome)`），工作线程因此是它的最后持有者。
    """
    resume = _resume_mod()
    entered, gate = threading.Event(), threading.Event()

    def resumer(task_id):
        entered.set()
        if not gate.wait(WAIT_S):
            raise RuntimeError("这道屏障没有被放行")
        return resume.outcome_from_receipt(task_id, _resume_receipt(task_id))

    host, panel, widget = _panel(
        on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))
    before = _threads(_view().RESUME_THREAD_NAME)
    ref = weakref.ref(widget)

    widget.request_resume()
    assert entered.wait(WAIT_S), "工作线程没有进续跑通道"
    started = _threads(_view().RESUME_THREAD_NAME) - before
    assert len(started) == 1, f"续跑线程没有停在通道里：{sorted(t.name for t in started)}"

    barrier = _DropBarrier(panel)                   # 先挂屏障，再放行工作线程
    caught = _excepthook()
    try:
        _drop(panel, widget)
        del widget
        gc.collect()
        assert ref() is None, (
            "工作线程还抓着这一行（工作线程闭包捕获了 QWidget）：行被摘掉之后它的最后一份 "
            "Python 引用在工作线程里放手，C++ 析构就发生在非 GUI 线程上（0xC0000374 那族）")
        gate.set()
        for thread in started:
            thread.join(WAIT_S)
    finally:
        threading.excepthook = threading.__excepthook__

    assert not any(thread.is_alive() for thread in started), "续跑线程没有收口"
    assert caught == [], f"工作线程在已销毁的控件上碰了 Qt：{caught}"
    said = barrier.wait()[0]
    assert "已经不在了" in said, said
    recorded = panel.dropped_results()
    assert recorded and recorded[-1][:2] == ("resume", TASK), recorded
    assert recorded[-1][2] == said, recorded


# --------------------------------------------------------------- 「停止这一个」
def test_a_stop_that_lands_after_its_row_was_dropped_is_discarded_not_drawn():
    """同一形状的第二处：`task.cancel` 的结局回来时那一行已经被摘掉了。"""
    from pet.assistant import task_tree

    entered, gate = threading.Event(), threading.Event()

    def canceller(task_id):
        entered.set()
        if not gate.wait(WAIT_S):
            raise RuntimeError("这道屏障没有被放行")
        return task_tree.CancelOutcome(task_id=task_id, accepted=True, settled=True,
                                       reason="", note="已停止这一个子任务")

    host, panel, widget = _panel(on_cancel=canceller)
    before = _threads("assistant-subtask-cancel")
    ref = weakref.ref(widget)

    widget.request_cancel()
    assert entered.wait(WAIT_S), "工作线程没有进停止通道"
    started = _threads("assistant-subtask-cancel") - before
    assert len(started) == 1, f"停止线程没有停在通道里：{sorted(t.name for t in started)}"

    barrier = _DropBarrier(panel)                   # 先挂屏障，再放行工作线程
    caught = _excepthook()
    try:
        _drop(panel, widget)
        del widget
        gc.collect()
        assert ref() is None, (
            "工作线程还抓着这一行（工作线程闭包捕获了 QWidget）：C++ 析构会发生在工作线程上")
        gate.set()
        for thread in started:
            thread.join(WAIT_S)
    finally:
        threading.excepthook = threading.__excepthook__

    assert not any(thread.is_alive() for thread in started), "停止线程没有收口"
    assert caught == [], f"工作线程在已销毁的控件上碰了 Qt：{caught}"
    said = barrier.wait()[0]
    assert "已经不在了" in said, said
    recorded = panel.dropped_results()
    assert recorded and recorded[-1][:2] == ("cancel", TASK), recorded


# --------------------------------------------------------------- 展开时的那次读
def test_a_read_that_lands_after_its_row_was_dropped_is_discarded_not_drawn():
    """第三处：`task.read` 的回音回来时那一行已经被摘掉了（答案仍只落纯 Python 事实）。"""
    entered, gate = threading.Event(), threading.Event()

    def child_reader(task_id):
        entered.set()
        if not gate.wait(WAIT_S):
            raise RuntimeError("这道屏障没有被放行")
        return None

    host, panel, widget = _panel(child_reader=child_reader)
    before = _threads(_view().READ_THREAD_NAME)
    ref = weakref.ref(widget)

    widget.toggle()                                  # 展开 → 起一条读
    assert entered.wait(WAIT_S), "工作线程没有进读口"
    started = _threads(_view().READ_THREAD_NAME) - before
    assert len(started) == 1, f"读线程没有停在读口里：{sorted(t.name for t in started)}"

    barrier = _DropBarrier(panel)                   # 先挂屏障，再放行工作线程
    caught = _excepthook()
    try:
        _drop(panel, widget)
        del widget
        gc.collect()
        assert ref() is None, (
            "工作线程还抓着这一行（工作线程闭包捕获了 QWidget）：C++ 析构会发生在工作线程上")
        gate.set()
        for thread in started:
            thread.join(WAIT_S)
    finally:
        threading.excepthook = threading.__excepthook__

    assert not any(thread.is_alive() for thread in started), "读线程没有收口"
    assert caught == [], f"工作线程在已销毁的控件上碰了 Qt：{caught}"
    said = barrier.wait()[0]
    assert "已经不在了" in said, said
    recorded = panel.dropped_results()
    assert recorded and recorded[-1][:2] == ("read", TASK), recorded


# --------------------------------------------------------------- 还活着的那一行
def test_a_result_for_a_row_that_is_still_listed_still_lands_on_it():
    """反向用例：行还在列表里时结局照旧落地（按 id 找回当前行不等于把结果丢掉）。"""
    resume = _resume_mod()
    entered, gate = threading.Event(), threading.Event()

    def resumer(task_id):
        entered.set()
        if not gate.wait(WAIT_S):
            raise RuntimeError("这道屏障没有被放行")
        return resume.outcome_from_receipt(task_id, _resume_receipt(task_id))

    host, panel, widget = _panel(
        on_resume=resumer,
        resume_verdict=lambda row: resume.verdict(row, parent_turn_live=True))

    widget.request_resume()
    assert entered.wait(WAIT_S), "工作线程没有进续跑通道"
    gate.set()

    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    widget.resumeResolved.connect(lambda _outcome: loop.quit())
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(int(WAIT_S * 1000))
    try:
        if widget.resume_outcome() is None:
            loop.exec()
    finally:
        timer.stop()

    assert widget.resume_outcome() is not None, "行还在列表里，结局却没有落地"
    assert widget.resume_outcome().accepted, widget.resume_outcome()
    assert panel.dropped_results() == (), panel.dropped_results()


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


def test_a_live_tick_from_the_subscription_thread_never_reaches_a_dropped_row():
    """`childLiveTick` 原先由订阅回调线程直接 emit：回调手里因此握着这一行。

    三件事一起钉住：回调线程只许投纯数据（行被摘掉之后 `weakref` 立刻断）、实时那一句
    必须经过跳板再由 GUI 线程按 child id 找回当前那一行、行与面板都没了之后不再投递。
    """
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    live = _LiveSubscription()
    host, panel, widget = _panel(child_reader=lambda task_id: _identity_view(),
                                 child_live=live)
    _expand_and_wait_for_read(widget, live)
    assert live.unsubscribed == 0

    posted: list = []
    panel._hop.posted.connect(lambda *args: posted.append(args))
    said: list = []
    panel.resultDropped.connect(said.append)

    ref = weakref.ref(widget)
    caught = _excepthook()
    try:
        _drop(panel, widget)
        del widget
        gc.collect()
        assert ref() is None, (
            "订阅回调还抓着这一行（回调是这一行的绑定方法）：行被摘掉之后它的最后一份 "
            "Python 引用在订阅回调线程里放手，C++ 析构就落在非 GUI 线程上（0xC0000374 那族）")

        _run_in_thread(live.callbacks[0], "迟到的实时进度")     # 行已经不在了
        QApplication.processEvents()
        assert len(posted) == 1, (
            f"实时那一句没有经过跳板（订阅回调线程只许投纯数据）：{posted}")
        assert said == [] and panel.dropped_results() == (), (
            f"实时那一句是易失的：行没了就没有归处，不该记成「结局丢了」：{said}")
        assert caught == [], f"订阅回调线程在已销毁的控件上碰了 Qt：{caught}"

        host.deleteLater()
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)
        del panel, host
        gc.collect()

        _run_in_thread(live.callbacks[0], "面板也没了")
        QApplication.processEvents()
        assert len(posted) == 1, "面板已经销毁，跳板还在投递"
        assert caught == [], f"订阅回调线程在已销毁的面板上碰了 Qt：{caught}"
    finally:
        threading.excepthook = threading.__excepthook__


if __name__ == "__main__":  # pragma: no cover - 手动跑时看得清是哪一条
    raise SystemExit(pytest.main([__file__, "-v"]))
