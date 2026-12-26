# -*- coding: utf-8 -*-
"""`AttachmentPreparer` 的投递跳板：C++ 析构与 wrapper 释放都必须在 GUI 线程。

**缺陷原状**（AUDIT-QT-WORKER-CLOSURES-20261213 P0-1）：`run()` 建的 `_PrepareHop` 没有
父对象，而 `work` 闭包直接持有它。用户在等附件时关窗 / 停止 → `run` 先清 `_job`（GUI 侧
放手）→ worker 收尾时释放帧里的 `hop`，**那是最后一个引用** → 无父 QObject 的 C++ 析构
发生在 `chat-attach-prepare` 线程。同族 dump 的形状见 `pet/qt_delivery.py` 模块头。

修好之后有两条判据，缺一不可：

1. hop 挂到真正的 GUI 宿主（`AttachmentPreparer`）上，宿主销毁即 C++ 析构，线程是 GUI；
2. worker 手里只有 `borrowed_channel` 的记号句柄，**不持有 hop**：宿主销毁之后 hop 的
   Python wrapper 的最后一次释放仍发生在 GUI 线程，而 worker 此时还卡在取材调用里。

第三条是行为判据：销毁发生在 worker 放行**之前**，放行之后 worker 投递不得抛
`RuntimeError`（这就是旧代码"只包一层 except"会漏掉的那一半）。
"""
from __future__ import annotations

import gc
import os
import threading
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

import shiboken6  # noqa: E402
from PySide6.QtCore import QCoreApplication, QEvent, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.chat import attachment_prepare as prep  # noqa: E402

app = QApplication.instance() or QApplication([])

GUI_THREAD = threading.main_thread().name
WAIT_S = 10.0


def _dispatch_deferred(*objects) -> None:
    """逐对象定向派发 DeferredDelete（对象已销毁时静默跳过）。

    进程级 ``sendPostedEvents(None, DeferredDelete)`` 被
    ``tests/conftest.py::_close_qt_top_level_widgets`` 否决：它会把别的测试/模块排下的
    删除任务集中引爆在当前用例上（全量套件偶发 0xC0000005、崩点随当前测试漂移的既定
    机制）。这里照 ``tests/conftest.py:421-423`` 的 `sendPostedEvents` 做法，只给自己排下的
    对象派发；同一形状的定向派发见 ``tests/test_overlay_topmost_watchdog.py:55`` 的 `_deliver_deletes`。
    """
    for obj in objects:
        if obj is None or not shiboken6.isValid(obj):
            continue
        try:
            QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
        except RuntimeError:
            pass


def _worker(name: str = prep.PREPARE_THREAD_NAME):
    return next((thread for thread in threading.enumerate() if thread.name == name), None)


def _begin_and_cancel(preparer, paths):
    """在事件循环里跑 `run()`（它自己阻塞），由一拍短定时器抓住 job 并取消。

    返回 `(outcome, job, destroyed)`；`destroyed` 记录 hop 的 `destroyed` 信号落在哪根线程。
    """
    seen: dict = {}
    destroyed: list = []

    def poll() -> None:
        job = preparer._job
        if job is None or "job" in seen:
            return
        seen["job"] = job
        timer.stop()
        preparer._hop.destroyed.connect(
            lambda *_args: destroyed.append(threading.current_thread().name))
        # 关窗 / 停止走的就是这条：立起原因并叫醒等待方。
        preparer.cancel(prep.PREPARE_CLOSED)

    timer = QTimer()
    timer.setInterval(2)
    timer.timeout.connect(poll)
    timer.start()
    try:
        outcome = preparer.run(paths)
    finally:
        timer.stop()
        # 断掉 timer → poll → timer 这条跨 C++ 的环：否则 poll 会一直吊着 preparer，
        # 让 hop 的 wrapper 永远不释放（这正是这条用例要量的东西）。
        timer.timeout.disconnect(poll)
        timer.deleteLater()
        # 只派发这一枚本地定时器（接收者定向），不碰进程级队列。
        _dispatch_deferred(timer)
    return outcome, seen["job"], destroyed


def test_hop_is_destroyed_with_its_host_on_the_gui_thread(tmp_path, monkeypatch):
    """宿主先销毁、worker 仍卡在取材里：hop 此时必须已经在 GUI 线程析构。"""
    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    host = QWidget()
    preparer = prep.AttachmentPreparer(host, stall=30.0)
    started, release = threading.Event(), threading.Event()

    def blocking_capture(paths, on_progress=None):
        started.set()
        assert release.wait(WAIT_S), "取材屏障没有被放行"
        return prep.ChatAttachmentSendPayload()

    monkeypatch.setattr(
        prep.AttachmentPreparer, "_capture", staticmethod(blocking_capture))

    worker = None
    try:
        outcome, job, destroyed = _begin_and_cancel(preparer, [tmp_path / "note.txt"])
        assert started.is_set(), "线程没有进取材调用"
        assert outcome.kind == "stopped", outcome

        hop = preparer._hop
        assert hop.parent() is not None, (
            "hop 又没有父对象：它的 C++ 生命周期只能由 Python 引用计数决定，"
            "worker 帧成了最后一个持有者时析构就落在 chat-attach-prepare 线程")
        assert isinstance(hop.parent(), prep.AttachmentPreparer), (
            f"hop 的父对象不是 GUI 宿主：{hop.parent()!r}")

        released: list = []
        hop_ref = weakref.ref(
            hop, lambda _ref: released.append(threading.current_thread().name))
        worker = _worker()
        assert worker is not None and worker.is_alive(), "worker 没有停在取材调用里"
        assert destroyed == [], "hop 不该在宿主销毁之前析构"

        # 关键一拍：只销毁宿主，不放行 worker。
        host.deleteLater()
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)

        assert shiboken6.isValid(hop) is False, (
            "宿主销毁之后 hop 的 C++ 对象还在：它没有挂在宿主上")
        assert destroyed == [GUI_THREAD], (
            f"hop 不是在 GUI 线程随宿主析构的（实际 {destroyed}）："
            "无父 QObject 的最后一次释放会落在 worker 线程")

        # worker 此刻仍活着；hop 的 wrapper 也不许靠 worker 帧续命。
        assert worker.is_alive(), "worker 此时仍应在跑（否则证明不了是 GUI 侧先放手）"
        # 等待器那两枚短定时器（`prepare_wait.await_completion` 里的 `QTimer(owner)`）
        # 是 preparer 的 Qt 子对象：上面 `host.deleteLater()` 销毁宿主树时，它们已随父
        # 对象在同一拍被 C++ 析构，不需要再做进程级冲刷（进程级派发会把别的测试排下的
        # 删除任务一起引爆，见 `_dispatch_deferred` 与守卫用例）。
        del job, hop, preparer
        gc.collect()
        assert hop_ref() is None, (
            "hop 的 Python wrapper 还被 worker 帧持有：宿主销毁之后它只能等线程收尾"
            "才放手，wrapper 的析构就落在非 GUI 线程上")
        assert released == [GUI_THREAD], (
            f"hop 的 wrapper 不是在 GUI 线程放手的（实际 {released}）")
        assert worker.is_alive(), "worker 不该因为宿主销毁而提前收口"
    finally:
        release.set()
        if worker is not None:
            worker.join(WAIT_S)

    assert worker is not None and not worker.is_alive(), "worker 没有收口"
    assert errors == [], f"worker 在已销毁的投递口上抛了异常：{errors}"


def test_releasing_after_the_host_is_gone_does_not_raise(tmp_path, monkeypatch):
    """宿主先死、worker 后投递：投不出去就丢弃，`RuntimeError` 不许穿进线程。

    这条与上一条分开，是因为上一条在拿到 job 之后就取消并释放了本地引用；这里的重点是
    **放行之后的那一次投递**本身。旧实现里 hop 无父、worker 又直接 `emit`，宿主先销毁时
    这一步要么在已删除对象上 emit，要么靠 worker 帧保住 hop 把析构推后——两条都不合纪律。
    """
    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    host = QWidget()
    preparer = prep.AttachmentPreparer(host, stall=30.0)
    started, release = threading.Event(), threading.Event()

    def blocking_capture(paths, on_progress=None):
        started.set()
        assert release.wait(WAIT_S), "取材屏障没有被放行"
        return prep.ChatAttachmentSendPayload()

    monkeypatch.setattr(
        prep.AttachmentPreparer, "_capture", staticmethod(blocking_capture))

    worker = None
    try:
        outcome, job, _destroyed = _begin_and_cancel(preparer, [tmp_path / "note.txt"])
        assert started.is_set() and outcome.kind == "stopped"
        worker = _worker()
        assert worker is not None and worker.is_alive()

        host.deleteLater()
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(preparer._hop) is False
        del job

        # 放行：worker 收尾时会投递一次；接收方早没了，必须静默丢弃。
        release.set()
        worker.join(WAIT_S)
        assert not worker.is_alive(), "worker 没有收口"
        app.processEvents()
    finally:
        release.set()
        if worker is not None:
            worker.join(WAIT_S)

    assert errors == [], f"worker 在已销毁的投递口上抛了异常：{errors}"


def test_a_live_host_still_receives_the_result(tmp_path, monkeypatch):
    """旧行为不许回退：宿主还活着时，取材结果照常回到 `run()`。"""
    host = QWidget()
    preparer = prep.AttachmentPreparer(host, stall=30.0)
    payload = prep.ChatAttachmentSendPayload(prompt="正文")

    monkeypatch.setattr(
        prep.AttachmentPreparer, "_capture",
        staticmethod(lambda paths, on_progress=None: payload))

    outcome = preparer.run([tmp_path / "note.txt"])
    assert outcome.kind == "", outcome
    assert outcome.payload is payload
    assert preparer.busy() is False
