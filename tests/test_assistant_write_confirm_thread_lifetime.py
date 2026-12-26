# -*- coding: utf-8 -*-
"""写确认条的线程边界：工具线程帧里不许挂 QWidget，条没了就丢弃并留一句。

现场（`pet/assistant/write_confirm.py` 的 `_Pending.surface`）：`_on_asked` 在 GUI 线程
摆出条之后，把 **QWidget 引用写进了工具线程 `ask()` 帧正握着的那个 `pending`**。条子一
离开页面（`_detach` 里 `deleteLater` 删的是 C++ 对象），Python 壳却还挂在工具线程的帧
上——`ask()` 返回时最后一次 Python 释放就发生在工具线程，QWidget 的 C++ 析构随之落在
那里（`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

本文件钉三条（`Event` / `wait` + 事件泵，不 sleep 赌时序）：

1. 条在 GUI 线程上销毁之后，它的 Python 壳必须已经死掉——而工具线程仍卡在 `ask()` 上；
2. 工具线程帧里的 `_Pending` 只有纯 Python（一个 QObject 都没有）；
3. 条没了之后没有回答的请求按不允许收口，`dialog()` 也不再返回一个死壳。
"""

from __future__ import annotations

import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from pet.assistant import write_confirm

LOG_NAME = "pet.assistant.write_confirm"


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(app, predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def _ask_in_tool_thread(bridge, box: dict) -> threading.Thread:
    def target() -> None:
        box["allowed"] = bridge("write_file", "create", "notes/a.txt")

    thread = threading.Thread(target=target, daemon=True, name="tool-write")
    thread.start()
    return thread


class _Host:
    """最小宿主：只要一个 `show_inline_write_confirm`，其余都按面板的既有签名。"""

    def __init__(self) -> None:
        self.body = QWidget()
        self.body.resize(520, 220)
        self.body.show()
        self.strips: list = []

    def show_inline_write_confirm(self, copy, confirm_text, *, on_decision, on_dismiss):
        strip = write_confirm.WriteConfirmStrip(copy, confirm_text=confirm_text, parent=self.body)
        strip.settled.connect(lambda allow, reason: on_decision(bool(allow), str(reason)))
        strip.taken_down.connect(lambda reason: on_dismiss(str(reason)))
        strip.show()
        self.strips.append(strip)
        return strip


@pytest.fixture
def host_surface(monkeypatch):
    """登记工具线程正在握着的 `_Pending`（**弱引用**：强引用会自己把壳钉住）。"""
    host = _Host()
    seen: list = []
    real_asked = write_confirm.WriteConfirmBridge._on_asked

    def _on_asked(self, pending):
        seen.append(weakref.ref(pending))
        return real_asked(self, pending)

    monkeypatch.setattr(write_confirm.WriteConfirmBridge, "_on_asked", _on_asked)
    bridge = write_confirm.WriteConfirmBridge(parent_provider=lambda: host, timeout_s=0.4)
    return host, bridge, seen


def test_the_tool_thread_holds_no_widget_and_the_strip_dies_on_the_gui_thread(
    qt_app, host_surface
):
    host, bridge, seen = host_surface
    box: dict = {}
    thread = _ask_in_tool_thread(bridge, box)
    assert _pump(qt_app, lambda: bool(host.strips) and bool(seen)), "写确认条没有摆出来"
    pending = seen[0]()
    assert pending is not None, "前置条件：工具线程应当正握着一份在飞的载荷"
    assert "surface" not in vars(pending), (
        "工具线程的 `_Pending` 里仍挂着条子：最后一次释放因此交给工具线程"
    )
    qt_values = [name for name, value in vars(pending).items() if isinstance(value, QObject)]
    assert not qt_values, f"工具线程的载荷里出现了 Qt 对象：{qt_values}"

    strip = host.strips.pop()
    wrapper = weakref.ref(strip)
    assert bridge.dialog() is strip, "前置条件：确认面应当就是这一条"
    strip.deleteLater()
    QCoreApplication.sendPostedEvents(strip, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(strip) is False, "前置条件：条子的 C++ 对象应当已经销毁"
    del strip
    assert wrapper() is None, (
        "条子在 GUI 线程上销毁之后，它的 Python 壳仍被工具线程的帧持有：`ask()` 返回时"
        "最后一次释放会落在工具线程上，QWidget 就在非 GUI 线程里析构"
    )
    assert thread.is_alive(), "前置条件：工具线程此时仍应在等回答"
    assert bridge.dialog() is None, "条子已经销毁，`dialog()` 不许再返回一个死壳"

    assert _pump(qt_app, lambda: not thread.is_alive(), timeout=10.0), "工具线程没有收口"
    assert box.get("allowed") is False, "条子没了 = 没有回答 = 不允许"


def test_a_live_strip_is_reached_by_token_only(qt_app, host_surface):
    """方向验证：条子仍由 GUI 侧持有，允许点击照旧回到工具线程。"""
    host, bridge, seen = host_surface
    box: dict = {}
    thread = _ask_in_tool_thread(bridge, box)
    assert _pump(qt_app, lambda: bool(host.strips)), "写确认条没有摆出来"
    # 真实点击：`confirm()` 认的是"同一个按钮先收到过真实 pressed"。
    QTest.mouseClick(host.strips[0].confirm_button, Qt.MouseButton.LeftButton)
    assert _pump(qt_app, lambda: not thread.is_alive(), timeout=10.0), "工具线程没有收口"
    assert box.get("allowed") is True
