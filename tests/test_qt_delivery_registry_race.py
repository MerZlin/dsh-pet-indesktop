# -*- coding: utf-8 -*-
"""登记表的所有权：worker 只留记号，**emit 只在 GUI 线程上发生**。

终审 R2（Astra）阻断项 1 判的是 `qt_delivery.SurfaceRegistry` 的协议：worker 的
`borrowed_channel` 在 worker 线程里 `get()` 到属主、`isValid()` 之后 `emit()`，
而 GUI 线程的 `destroyed` 回调正把同一条登记 `pop()` 掉并把 C++ 对象销毁。三条事实
叠在一起就是竞态：取到属主 → GUI 摘登记并销毁 → worker 在已销毁的属主上 emit。

判据（`Event` / `join` / `sendPostedEvents`，不 sleep）：

1. **emit 的线程**：worker 投出去的每一次都必须在 GUI 线程上落成 emit；
2. **属主不被 worker 触碰**：worker 的投递路径上不许出现对属主的属性访问；
3. **排队之后接收方死了 → 丢弃并留记录**：不崩、不重复、有记录；
4. **并发**：多根 worker 一直投，GUI 侧同时销毁 + 摘登记，不崩、不重复；
5. **建口 / 落点必须在 GUI 线程**：worker 线程上建的口只能排队（并留一条明确 error），
   落点建在 worker 上不登记、不留无法回收的强引用，投递口安全退化成 `None`；
6. **app 销毁之后 `hand_off` 返回 False**：没有 GUI 线程可以接这份释放。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import weakref
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from pet import qt_delivery
from pet.assistant import offthread
from pet.assistant.offthread import ResultPort
from tests.test_assistant_task_tree_row_lifetime import WAIT_S, _excepthook

LOG_NAME = "pet.qt_delivery"
OFFTHREAD_LOG = "pet.assistant.offthread"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _flush() -> None:
    """把排队信号与排空事件落地（不猜时序：只在确定有东西可派发时调用）。

    排队信号送来的是 `QMetaCallEvent`、`qt_delivery` 的排空点是投给 `_Pump` 的私有
    事件，两者都由 `processEvents()` 在本拍派发。**不要**用无接收者的
    `sendPostedEvents()`——那个会把整个进程的排队事件（含别的测试排下的
    `DeferredDelete`）一起引爆在当前用例上（`tests/conftest.py::_close_qt_top_level_widgets`
    已否决，见 `tests/test_assistant_pump_scope_guard.py`；
    `tests/test_assistant_offthread_imports.py::_deliver_queued` 是同一口径）。
    本文件里属主自己的 `DeferredDelete` 一律用 `sendPostedEvents(port, …)` 定向派发。
    """
    app = _qapp()
    for _ in range(3):
        app.processEvents()


def _gui_name() -> str:
    return threading.current_thread().name


class _WatchedPort(ResultPort):
    """记下 `posted` 被哪根线程访问过：属主被 worker 摸到就是竞态的那条路。"""

    def __init__(self) -> None:
        object.__setattr__(self, "touched", [])
        super().__init__()

    def __getattribute__(self, name):
        if name == "posted":
            object.__getattribute__(self, "touched").append(threading.current_thread().name)
        return object.__getattribute__(self, name)


def _connect(port) -> list:
    """收起每一次真的落到接收方手里的结局，连同**`emit` 是在哪根线程上发生的**。

    钉 `DirectConnection` 才能看见 `emit` 的那根线程：排队连接会把槽挪到 GUI 线程上跑，
    那样"哪根线程 emit 的"就看不出来了。
    """
    landed: list = []
    port.posted.connect(
        lambda payload: landed.append((payload, threading.current_thread().name)),
        Qt.ConnectionType.DirectConnection)
    return landed


def _run(poster, payload, name: str):
    """一根 worker：只做一次投递，把返回值放进字典。"""
    returned: dict = {}
    go, done = threading.Event(), threading.Event()

    def worker():
        go.wait(WAIT_S)
        try:
            returned["value"] = poster(payload)
        except BaseException as failure:  # noqa: BLE001 - 线程里的异常必须回显给断言
            returned["error"] = failure
        done.set()

    thread = threading.Thread(target=worker, name=name, daemon=True)
    thread.start()
    return thread, returned, go, done


# --------------------------------------------------------------- 1) emit 的线程
def test_a_worker_post_emits_on_the_gui_thread_and_never_touches_the_surface():
    """worker 投一次：落成 emit 的必须是 GUI 线程，而且 worker 没碰过属主。

    旧实现的红点：`_poster` 在 worker 线程里 `board.get(token)` 拿到属主、判活、emit，
    于是 `posted` 的属性访问与槽函数都发生在 worker 线程上——GUI 侧同一拍销毁对象时，
    `get → destroyed.pop → isValid/emit` 就会交叠。
    """
    _qapp()
    gui = _gui_name()
    port = _WatchedPort()
    landed = _connect(port)
    post = port.port()

    thread, returned, go, done = _run(post, {"n": 1}, "registry-race-single")
    go.set()
    assert done.wait(WAIT_S), "worker 没有回来"
    thread.join(WAIT_S)
    _flush()

    assert "error" not in returned, returned.get("error")
    assert returned.get("value") is True, "这一次投递本来有接收方，不该被拒"
    assert [payload for payload, _thread in landed] == [{"n": 1}], (
        f"投递没有真的到接收方：{landed}")
    assert [thread_name for _payload, thread_name in landed] == [gui], (
        f"emit 落在了非 GUI 线程上（{landed}）：GUI 侧同一拍销毁属主就是那条竞态的窗口")
    touched_off_gui = [name for name in port.touched if name != gui]
    assert touched_off_gui == [], (
        f"worker 线程上解析/使用了属主（{touched_off_gui}）："
        "这正是 get → destroyed.pop → isValid/emit 的交叠")


# --------------------------------------------------------------- 2) 排队后失效
def test_a_post_queued_before_the_surface_died_is_dropped_and_recorded(caplog):
    """投递已经排上、接收方在排空之前死掉：丢弃 + 一句记录，绝不补一次回调。"""
    _qapp()
    port = _WatchedPort()
    landed = _connect(port)
    post = port.port()

    thread, returned, go, done = _run(post, "late", "registry-race-late")
    go.set()
    assert done.wait(WAIT_S), "worker 没有回来"
    thread.join(WAIT_S)
    assert returned.get("value") is True, "投递当时接收方还在，不该被拒"

    # 排空发生在下面：这一拍里 GUI 侧销毁属主（`destroyed` 摘登记）。
    port.deleteLater()
    QCoreApplication.sendPostedEvents(port, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(port) is False, "前置条件：属主的 C++ 对象应当已经销毁"

    with caplog.at_level(logging.INFO, logger=LOG_NAME):
        _flush()

    assert landed == [], f"接收方已经死了，却还补了一次回调：{landed}"
    records = [record.getMessage() for record in caplog.records]
    assert any("丢弃" in message for message in records), (
        f"这一次投递被丢掉了却没有留下记录：{records}")


# --------------------------------------------------------------- 3) 并发 × 销毁
def test_concurrent_posts_while_the_gui_unregisters_never_crash_or_duplicate(caplog):
    """四根 worker 一直投，GUI 侧同时销毁 + 摘登记：不崩、不重复、留记录。"""
    _qapp()
    gui = _gui_name()
    port = _WatchedPort()
    landed = _connect(port)
    post = port.port()

    stop = threading.Event()
    lock = threading.Lock()
    sent: list = []
    caught = _excepthook()
    started = threading.Barrier(5)   # 四根 worker + 判据这一边

    def worker(index: int):
        def run() -> None:
            started.wait(WAIT_S)
            for n in range(20000):
                if stop.is_set():
                    return
                payload = (index, n)
                with lock:
                    sent.append(payload)
                post(payload)
        return run

    threads = [threading.Thread(target=worker(i), name=f"registry-race-{i}", daemon=True)
               for i in range(4)]
    satisfied = False
    try:
        for thread in threads:
            thread.start()
        started.wait(WAIT_S)
        # GUI 侧同一拍销毁属主：`destroyed` 把登记摘掉，排空从此找不到接收方。
        port.deleteLater()
        QCoreApplication.sendPostedEvents(port, QEvent.Type.DeferredDelete)
        stop.set()
        for thread in threads:
            thread.join(WAIT_S)
        assert not any(thread.is_alive() for thread in threads), "worker 没有收口"
        _flush()

        assert caught == [], f"worker 在已销毁的属主上碰了 Qt：{caught}"
        payloads = [payload for payload, _thread in landed]
        assert len(payloads) == len(set(payloads)), "同一次结局被投递了两遍"
        assert set(payloads) <= set(sent), "收到了没有人投过的结局"
        assert all(name == gui for _payload, name in landed), (
            "emit 落在了非 GUI 线程上")
        satisfied = True
    finally:
        stop.set()
        threading.excepthook = threading.__excepthook__
        if not satisfied:                     # 红轮也不许把 worker 永远卡在这里
            for thread in threads:
                thread.join(WAIT_S)

    # 已摘登记之后的投递：拒绝，并留下属于这一次的记录。
    later = port.port()
    with caplog.at_level(logging.INFO, logger=OFFTHREAD_LOG):
        assert offthread.deliver(later, {"n": "after"}, what="摘登记之后的投递") is False, (
            "登记已经摘掉了，投递却还被接受")
    records = [record.getMessage() for record in caplog.records]
    assert any("摘登记之后的投递" in message and "丢弃" in message for message in records), (
        f"摘登记之后的投递没有被记录：{records}")


# --------------------------------------------------------------- 4) 建口的线程
def test_a_poster_built_on_a_worker_thread_queues_and_emits_on_the_gui_thread(caplog):
    """在 worker 线程里建口（`port.port()`）再投递：emit 仍必须在 GUI 线程上落成。

    旧实现的红点：`_poster` 只拿"建口那一拍的线程"当判据，worker 里建的口在 worker 里
    投递就被判成"同线程"，当场 `_deliver`——`posted` 的属性访问与槽函数都发生在 worker
    上，`get → destroyed.pop → isValid/emit` 的交叠窗口原样存在。建口在非 GUI 线程是
    明确误用：必须留一条 error，而且这个口之后只能排队。
    """
    _qapp()
    gui = _gui_name()
    #: 排空点由 GUI 侧建（真实产品里第一个投递口就在 GUI 线程上建）：这里显式挂一次，
    #: 不依赖同文件里别的用例先跑过。
    assert qt_delivery._INBOX.attach() is not None, "前置条件：这一根应当是 Qt 的 GUI 线程"
    base = len(offthread._REACH)
    port = _WatchedPort()                  # 落点本身在 GUI 侧登记（强引用在 _REACH）
    assert len(offthread._REACH) == base + 1
    landed = _connect(port)
    returned: dict = {}
    done = threading.Event()

    def worker():
        try:
            post = port.port()             # 建口这一拍不在 GUI 线程：误用
            returned["post"] = post
            returned["value"] = post({"n": 2})
        except BaseException as failure:   # noqa: BLE001 - 线程里的异常必须回显给断言
            returned["error"] = failure
        done.set()

    thread = threading.Thread(target=worker, name="registry-race-build", daemon=True)
    try:
        with caplog.at_level(logging.ERROR, logger=LOG_NAME):
            thread.start()
            assert done.wait(WAIT_S), "worker 没有回来"
            thread.join(WAIT_S)
            _flush()

        assert "error" not in returned, returned.get("error")
        assert returned.get("value") is True, "这一次投递本来有接收方，不该被拒"
        assert [payload for payload, _thread in landed] == [{"n": 2}], (
            f"投递没有真的到接收方：{landed}")
        assert [thread_name for _payload, thread_name in landed] == [gui], (
            f"建口在 worker 线程之后，emit 就地落在了 worker 上（{landed}）："
            "这正是 `get → destroyed.pop → isValid/emit` 的交叠窗口")
        assert [name for name in port.touched if name != gui] == [], (
            f"worker 线程上解析/使用了属主（{port.touched}）：建口确定在非 GUI 线程时"
            "连名字校验都不该碰属主")
        records = [record.getMessage() for record in caplog.records]
        assert any("非 GUI 线程" in message for message in records), (
            f"worker 线程建口没有留下明确错误：{records}")
    finally:
        port.deleteLater()
        QCoreApplication.sendPostedEvents(port, QEvent.Type.DeferredDelete)
    assert len(offthread._REACH) == base, (
        f"`_REACH` 没有回到基线：{len(offthread._REACH)} != {base}")


# --------------------------------------------------------------- 5) 落点的构造
def test_a_result_port_created_on_a_worker_thread_is_refused_and_released(caplog):
    """落点建在 worker 线程：不登记、留 error、可被回收，投递口安全退化成 `None`。

    旧实现的红点：`_register` 无条件把落点放进 `_REACH`（强引用）。这份引用只有
    `destroyed` 会摘，而 `destroyed` 在属主自己的线程发出、`_items` 却只归 GUI 线程
    读写；更直接的后果是这张表成了它唯一的持有者——对象永远不析构，登记永远不摘，
    一条无法回收的强引用。
    """
    _qapp()
    base = len(offthread._REACH)
    caught = _excepthook()
    seen: dict = {}
    ready, done = threading.Event(), threading.Event()

    def worker():
        ready.wait(WAIT_S)
        try:
            port = ResultPort()            # 落点建在 worker 线程：误用
            seen["post"] = port.port()
            seen["ref"] = weakref.ref(port)
            del port
        except BaseException as failure:   # noqa: BLE001 - 线程里的异常必须回显给断言
            seen["error"] = failure
        done.set()

    thread = threading.Thread(target=worker, name="registry-race-build-port", daemon=True)
    try:
        with caplog.at_level(logging.ERROR, logger=OFFTHREAD_LOG):
            thread.start()
            ready.set()
            assert done.wait(WAIT_S), "worker 没有回来"
        thread.join(WAIT_S)

        assert "error" not in seen, seen.get("error")
        assert seen.get("post") is None, "非 GUI 线程建的落点还发得出投递口"
        assert seen["ref"]() is None, (
            "非 GUI 线程建的落点没有被释放：登记表成了它唯一的持有者（永远摘不掉）")
        assert len(offthread._REACH) == base, (
            f"非 GUI 线程建的落点被登记进了 GUI 侧登记表：{len(offthread._REACH)} != {base}")
        with caplog.at_level(logging.INFO, logger=OFFTHREAD_LOG):
            assert offthread.deliver(seen["post"], ("payload",),
                                     what="非 GUI 线程建的落点") is False, (
                "没有投递口的落点应当安全退化成 False，而不是抛进 worker")
        records = [record.getMessage() for record in caplog.records]
        assert any("非 GUI 线程" in message for message in records), (
            f"非 GUI 线程建落点没有留下明确错误：{records}")
    finally:
        threading.excepthook = threading.__excepthook__
    assert caught == [], f"worker 在登记表上碰了 Qt：{caught}"


# --------------------------------------------------------------- 6) app 销毁之后
_HAND_OFF_SCRIPT = r"""
import shiboken6
from PySide6.QtCore import QCoreApplication, QObject
from PySide6.QtWidgets import QApplication

from pet import qt_delivery

app = QApplication([])
owner = QObject()
assert qt_delivery.hand_off(owner) is True, "app 活着时 hand_off 应当接受"
QCoreApplication.processEvents()
shiboken6.delete(app)
assert QApplication.instance() is None, "前置条件：QApplication 应当已经销毁"
assert qt_delivery.qt_loaded() is True, "前置条件：这个进程里的 PySide6 仍在"
assert qt_delivery.hand_off(owner) is False, "app 销毁之后 hand_off 必须返回 False"
print("HANDOFF_OK")
"""


def test_hand_off_refuses_after_the_application_is_destroyed():
    """app 销毁之后 `hand_off` 返回 False：已经没有 GUI 线程可以接这份释放。

    旧用例只覆盖"没有 Qt"（headless）与"app 活着"两条分支；`QApplication.instance()`
    变成 None 的那一条（进程收尾 / 测试里换过一个 app）没有被走过，返回 True 就等于
    把释放排给一个不存在的接收方。
    """
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [sys.executable, "-c", _HAND_OFF_SCRIPT], cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert "HANDOFF_OK" in completed.stdout, (completed.stdout, completed.stderr)

