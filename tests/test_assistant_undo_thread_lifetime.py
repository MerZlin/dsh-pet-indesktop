# -*- coding: utf-8 -*-
"""`UndoUIMixin` 的投递跳板：C++ 析构与 wrapper 释放都必须在 GUI 线程。

**缺陷原状**（AUDIT-QT-WORKER-CLOSURES-20261213 P0-2）：`undo_turn()` 建 `_UndoHop()`
没有父对象，而 `work` 闭包直接持有它。`/undo` 在飞时关窗 →
`_cancel_command_confirmation()` 先清 `_undo_job`（GUI 侧放手）→ worker 收尾时释放帧里的
`hop`，**那是最后一个引用** → 无父 QObject 的 C++ 析构落在 `assistant-undo` 线程。

修好之后同样是两条判据 + 一条行为判据：

1. hop 挂到真正的 GUI 宿主（`self`，生产里是 `AssistantPanel`），宿主销毁即 C++ 析构；
2. worker 手里只有 `borrowed_channel` 的记号句柄，**不持有 hop**：宿主销毁之后 wrapper 的
   最后一次释放仍在 GUI 线程，而 worker 此时还卡在 `sink.restore()` 里；
3. 放行之后 worker 的那一次投递不得抛 `RuntimeError`。

宿主用最小 QWidget + `UndoUIMixin`（与生产同一个 mixin、同一条 `undo_turn` 路径），
不依赖整块 `AssistantPanel` 的其它生命周期。
"""
from __future__ import annotations

import gc
import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

import shiboken6  # noqa: E402
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

from pet.assistant.undo_ui import UndoUIMixin  # noqa: E402

app = QApplication.instance() or QApplication([])

GUI_THREAD = threading.main_thread().name
WAIT_S = 10.0
WORKER_NAME = "assistant-undo"


def _worker():
    return next((thread for thread in threading.enumerate() if thread.name == WORKER_NAME), None)


def _pump_until(predicate, timeout=WAIT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


class _Report:
    """`_on_undo_finished` 读到的报告（只在"宿主还活着"那条用例里会跑到）。"""

    def __init__(self, ok=False, reason="没有可恢复的快照"):
        self.results = []
        self.ok = ok
        self.reason = reason
        self.restored = 0
        self.refused = 0
        self.failed = 0


class _Sink:
    """`sink.restore()` 卡在屏障上，模拟大目录恢复要一两秒。"""

    def __init__(self, started, release):
        self._started = started
        self._release = release

    def restore(self):
        self._started.set()
        assert self._release.wait(WAIT_S), "恢复屏障没有被放行"
        return _Report()


class _Host(QWidget, UndoUIMixin):
    """最小 GUI 宿主：只提供 `undo_turn` 走到的那几个属性与方法。"""

    def __init__(self):
        super().__init__()
        self._busy = False
        self._undo_job = None
        self._undo_seq = 0
        self._pending_rewind_turn = ""
        self._confirm_pending = None
        self._rewind_owed = []
        self._bubbles = []
        self.states: list = []
        self.sink = None
        self.stop_button = QPushButton(self)

    def _undo_target_turn(self):
        return "turn-1"

    def _rewind_for(self, turn):
        return self.sink

    def _set_state(self, text, kind=""):
        self.states.append((text, kind))

    def _set_problem(self, *_args, **_kwargs):
        pass

    def _clear_problem(self, *_args, **_kwargs):
        pass

    def _hide_rewind_entries(self, turn):
        pass

    def _flush_rewind_owed(self):
        pass

    def _cancel_command_confirmation(self):
        """宿主关窗钩子的撤回段（生产里的同一段见 `pet/assistant/panel.py::AssistantPanel._cancel_command_confirmation`）。"""
        self._pending_rewind_turn = ""
        self._undo_seq += 1
        self._undo_job = None
        self.stop_button.setVisible(self._busy)
        self._rewind_owed = []


def test_undo_hop_is_destroyed_with_its_host_on_the_gui_thread(monkeypatch):
    """关窗先清 `_undo_job`、worker 仍卡在恢复里：hop 必须在 GUI 线程随宿主析构。"""
    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    host = _Host()
    started, release = threading.Event(), threading.Event()
    host.sink = _Sink(started, release)

    worker = None
    try:
        said = host.undo_turn("turn-1")
        assert said.startswith("正在撤回"), said
        assert started.wait(WAIT_S), "worker 没有进恢复调用"

        job = host._undo_job
        assert job is not None, "这件活没有登记在面板上"
        hop = host._undo_hop
        assert hop.parent() is not None, (
            "hop 又没有父对象：worker 帧成了最后一个持有者时，C++ 析构会落在 "
            "assistant-undo 线程")
        assert isinstance(hop.parent(), _Host), f"hop 的父对象不是 GUI 宿主：{hop.parent()!r}"

        destroyed: list = []
        hop.destroyed.connect(
            lambda *_args: destroyed.append(threading.current_thread().name))
        released: list = []
        hop_ref = weakref.ref(
            hop, lambda _ref: released.append(threading.current_thread().name))

        worker = _worker()
        assert worker is not None and worker.is_alive(), "worker 没有停在恢复调用里"

        # 关窗走的那一条：清 `_undo_job`（GUI 侧放手），不 join 线程。
        host._cancel_command_confirmation()
        assert host._undo_job is None, "关窗没有清掉在途的撤回"

        host.deleteLater()
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)

        assert shiboken6.isValid(hop) is False, (
            "宿主销毁之后 hop 的 C++ 对象还在：它没有挂在宿主上")
        assert destroyed == [GUI_THREAD], (
            f"hop 不是在 GUI 线程随宿主析构的（实际 {destroyed}）")

        assert worker.is_alive(), "worker 此时仍应在跑（否则证明不了是 GUI 侧先放手）"
        del job, hop, host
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


def test_releasing_after_close_does_not_raise(monkeypatch):
    """宿主先死、worker 后投递：投不出去就丢弃，`RuntimeError` 不许穿进线程。"""
    errors: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    host = _Host()
    started, release = threading.Event(), threading.Event()
    host.sink = _Sink(started, release)

    worker = None
    try:
        host.undo_turn("turn-1")
        assert started.wait(WAIT_S)
        job = host._undo_job
        hop = host._undo_hop
        host._cancel_command_confirmation()
        worker = _worker()
        assert worker is not None and worker.is_alive()

        host.deleteLater()
        QCoreApplication.sendPostedEvents(host, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(hop) is False
        del job

        release.set()
        worker.join(WAIT_S)
        assert not worker.is_alive(), "worker 没有收口"
        app.processEvents()
    finally:
        release.set()
        if worker is not None:
            worker.join(WAIT_S)

    assert errors == [], f"worker 在已销毁的投递口上抛了异常：{errors}"


def test_a_live_host_still_gets_the_report():
    """旧行为不许回退：宿主还活着时，报告照常排队回到 `_on_undo_finished`。"""
    host = _Host()
    started, release = threading.Event(), threading.Event()
    host.sink = _Sink(started, release)
    release.set()  # 这条用例不卡：恢复立即返回

    said = host.undo_turn("turn-1")
    assert said.startswith("正在撤回"), said
    assert _pump_until(lambda: host._undo_job is None), "报告没有回到 GUI 线程"
    assert host.states, "报告落地时没有更新状态行"
    # 报告是一份失败回执（`_Report` 默认 ok=False），这里只钉"它真的被处理了"。
    assert any("没撤回" in text or "撤回" in text for text, _kind in host.states)
