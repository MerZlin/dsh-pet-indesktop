"""设置窗的探测线程不许以窗口为 Qt 父对象。

**为什么这批用例存在**：`_ProbeThread` 的第三个参数曾经传 `self`（设置窗），于是窗口
被 `deleteLater()` 拆掉时 `~QObject` 顺手删掉一个**仍在跑**的 `QThread`——Qt 6.11 的
`QThread::~QThread` 见到线程仍在跑就 `qFatal`，整个进程 abort（Windows 退出码
0xC0000409），既没有 Python 异常也没有 traceback，pytest 连一行摘要都来不及打。产品
里 `closeEvent` 那条「探测中不许关」的保护挡不住窗口析构 / 父对象析构 / 应用退出这三条
路径，所以线程的存活权必须从窗口手里拿走，交给模块级登记表 `_LIVE_PROBES`。

**因此 `test_deleting_the_window_mid_probe_keeps_the_process_alive` 做不到「先红后绿」**：
修复前它红的方式不是断言失败，而是 `qFatal` 打死整个 pytest 进程（0xC0000409），后面
的用例一起消失。这里只能保证它修复后稳定绿：线程没有 Qt 父对象 → 窗口析构碰不到它，
收口由 `shutdown_live_probes()` 负责。
"""
from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant.ai_settings import (  # noqa: E402
    _LIVE_PROBES,
    _ProbeThread,
    shutdown_live_probes,
)
from tests.test_ai_settings_panel import build  # noqa: E402

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _drain_probes_after_each_test():
    """每条用例收尾都不许留活线程：留下的会在下一个测试的窗口析构里引爆。"""
    yield
    assert shutdown_live_probes(5000) == 0


def pump_until(predicate, timeout=5):
    """只推进本进程的事件队列，直到条件成立（不 sleep 猜时间）。"""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.001)
    assert predicate(), "Qt 事件没送到"


def test_probe_thread_has_no_qt_parent():
    """父对象必须是 `None`：窗口一旦拥有线程，窗口怎么死就决定线程的死法。"""
    bare = _ProbeThread(lambda target: None, {})
    assert bare.parent() is None

    window, _connection = build(app, probe=lambda target: "探测结果")
    try:
        window._on_test_connection()
        assert window._probe_thread is not None
        assert window._probe_thread.parent() is None, "探测线程又被挂到窗口上了"
    finally:
        window._shutdown_live_for_tests()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_deleting_the_window_mid_probe_keeps_the_process_alive():
    """窗口在探测途中被销毁：进程活着，线程由登记表收干净。

    修复前这条用例的结局是进程 abort（0xC0000409），见模块 docstring。
    """
    started = threading.Event()
    release = threading.Event()

    def never_returns(target):
        started.set()
        release.wait(8)
        return "探测结果（窗口早就不在了）"

    window, _connection = build(app, probe=never_returns)
    window.show()
    pump_until(started.is_set)
    thread = window._probe_thread
    assert thread is not None and thread.isRunning(), "线程还没跑起来，这条用例就没测到点子上"

    # 关键一步：绕开 closeEvent 直接销毁窗口（测试收口 / 窗口析构 / 应用退出都是这条路）。
    window.deleteLater()
    QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    # 走到这里就说明进程还活着：父对象是窗口的话，上面那行已经 qFatal 了。
    assert thread.isRunning() or thread.isFinished()
    release.set()
    assert shutdown_live_probes(5000) == 0
    assert thread not in _LIVE_PROBES


def test_shutdown_live_probes_counts_what_it_could_not_join():
    """等不到的线程如实报数，不假装收干净（返回值是真凭据）。"""
    started = threading.Event()
    release = threading.Event()

    def held(target):
        started.set()
        release.wait(8)
        return "结束"

    thread = _ProbeThread(held, {})
    thread.start()
    try:
        assert started.wait(5)
        assert shutdown_live_probes(50) == 1
        assert thread in _LIVE_PROBES
    finally:
        release.set()
        assert shutdown_live_probes(5000) == 0


def test_shutdown_live_probes_is_idempotent_for_a_finished_thread():
    """已经自然结束的线程：摘两次都返回 0，不抛也不重复删。"""
    done = threading.Event()

    def quick(target):
        done.set()
        return "结束"

    thread = _ProbeThread(quick, {})
    thread.start()
    assert done.wait(5)
    assert thread.wait(5000)
    assert shutdown_live_probes(5000) == 0
    assert thread not in _LIVE_PROBES
    assert shutdown_live_probes(5000) == 0
