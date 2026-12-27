# -*- coding: utf-8 -*-
"""控件当线程属主的那一族：worker 帧里只许有纯数据 + 投递口。

这一批收的是 `LANE-BIND-FIX-20261211.md` §8 登记的最后 7 处
`Thread(target=self._xxx)`——属主是控件，target 是它的绑定方法：

1. `pet/window.py` 「看看屏幕」；
2. `pet/agent_link/channel_dialog.py` 外部对话订阅；
3. `pet/character_packs_page.py` 一键下载全部；
4. `pet/character_packs_page.py` 单分件下载；
5. `pet/chat/ai_settings_page.py` 连接测试；
6. `pet/chat/settings_dialog.py` 连接测试；
7. `pet/screen_capture/ask_dialog.py` 截图问答。

旧形状的后果不是"泄漏"而是**析构落在非 GUI 线程**：控件被 `deleteLater` 之后 Python 壳
仍挂在 worker 帧上，线程收尾时最后一次释放（QWidget 的 C++ 析构）就发生在工作线程——
`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`。

七条判据同一个形状（`Event` / `join` / `sendPostedEvents`，不 sleep 赌时序、不用固定
延时）：

1. worker 真的停在一次调用中间（`entered` 已置位，线程还活着）；
2. 控件在 GUI 线程上销毁之后，它的 Python 壳必须已经死掉——而 worker 仍卡在那次调用里；
3. worker 跑完不许抛（`threading.excepthook` 一条都不许有）；
4. 这一次结局被丢弃，而且留下了记录（`offthread.deliver` 那一句）。
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Signal
from PySide6.QtWidgets import QApplication, QWidget

from pet.assistant import offthread
from pet.agent_link import dsh_channel
from pet.config import Config

LOG_NAME = "pet.assistant.offthread"
DROPPED = "接收方已经不在了"
#: 宽预算：worker 卡在调用里等测试放行，没有一次是"猜时间"等出来的。
WAIT_S = 20.0


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def worker_errors():
    """整条用例期间 worker 里逃出来的异常（含测试放行、收线之后那一段）。

    做成夹具而不是写在用例体里：`with` 必须罩住 `gate.release()` 之后的那一段，
    否则"worker 在已销毁的控件上碰了 Qt"这件事会跑到钩子之外去报。
    """
    caught = _Caught()
    with caught:
        yield caught


class _Gate:
    """一根停在调用中间的 worker：`entered` 之后要 `release` 才回来。"""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()


class _Caught:
    """`threading.excepthook`：worker 里逃出来的异常一条都不许有。"""

    def __init__(self) -> None:
        self.errors: list = []
        self._previous = None

    def __enter__(self):
        self._previous = threading.excepthook

        def hook(args):
            self.errors.append(f"{args.exc_type.__name__}: {args.exc_value}")

        threading.excepthook = hook
        return self

    def __exit__(self, *_exc):
        threading.excepthook = self._previous
        return False


def _destroy(widget) -> weakref.ref:
    """在 GUI 线程上销毁控件，返回它的弱引用（壳死没死由调用方断言）。"""
    shell = weakref.ref(widget)
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(widget) is False, "前置条件：控件的 C++ 对象应当已经销毁"
    return shell


def _worker_since(before: set) -> threading.Thread:
    fresh = [thread for thread in threading.enumerate() if thread not in before]
    assert len(fresh) == 1, f"这一次应当只起一根 worker：{fresh}"
    return fresh[0]


def _assert_dropped(messages: list[str], what: str) -> None:
    assert any(what in message and DROPPED in message for message in messages), (
        f"这一次结局被丢弃了却没有留下记录（{what}）：{messages}")


def _worker_holds(thread: threading.Thread, target) -> bool:
    """worker 的调用栈里有没有这个对象（含 `partial` / 绑定方法的实参）。

    这是「worker 帧握着控件」的直接判据：旧形状的栈上有 `self`（target 是它的绑定
    方法），所以这里会命中；新形状的栈上只有纯数据和投递口。
    """
    import functools
    import inspect
    import sys

    def holds(value, depth: int = 0) -> bool:
        if value is target:
            return True
        if depth >= 3:
            return False
        if isinstance(value, functools.partial):
            return (any(holds(item, depth + 1) for item in value.args)
                    or any(holds(item, depth + 1) for item in (value.keywords or {}).values()))
        if inspect.ismethod(value) and value.__self__ is not None:
            return holds(value.__self__, depth + 1)
        return False

    frame = sys._current_frames().get(thread.ident)
    while frame is not None:
        if any(holds(value) for value in frame.f_locals.values()):
            return True
        frame = frame.f_back
    return False


# --------------------------------------------------------------- 1. 看看屏幕
def test_a_deleted_pet_window_is_not_held_by_the_look_worker(qt_app, caplog, monkeypatch, worker_errors,
                                                             tmp_path):
    from pet import vision
    from pet.window import PetWindow
    from tests.test_context_menu_lifecycle import FakeLibrary

    gate = _Gate()

    def slow_look(provider, system_prompt, pet_name=""):
        gate.entered.set()
        gate.release.wait(WAIT_S)
        return "看到了", "chrome"

    monkeypatch.setattr(vision, "look_at_screen_reply", slow_look)
    monkeypatch.setattr("pet.chat.models.SecretStore.available", True)
    monkeypatch.setattr("pet.chat.models.SecretStore.get", lambda self, ref: "test-vision-key")
    window = PetWindow(FakeLibrary(), Config(tmp_path))
    before = set(threading.enumerate())
    window._on_look_screen()
    assert gate.entered.wait(WAIT_S), "worker 没有进入识屏调用"
    worker = _worker_since(before)

    try:
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(window) is False, (
            "前置条件：窗口的 C++ 对象应当已经销毁")
        # 这一处用"栈上没有窗口"而不是"壳已释放"：窗口的 Python 壳还被几根
        # Qt 侧控制器（`WindowsPerPixelInputController` / `EdgeProbeController` /
        # `ThrowEggController`）与它们的信号连接持着——那是**另一族**持有关系
        # （线程无关，本批不动），在这里测它只会测出别人的问题。判据换成
        # worker 的调用栈里有没有这个窗口：旧形状（target=绑定方法）必然命中。
        assert _worker_holds(worker, window) is False, (
            "worker 的调用栈里还握着窗口（旧形状：target 是窗口的绑定方法）："
            "线程收尾时最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口"
    _assert_dropped([r.getMessage() for r in caplog.records], "看看屏幕结局")


# --------------------------------------------------------------- 2. 外部对话订阅
def test_a_deleted_channel_dialog_is_not_held_by_the_stream_worker(qt_app, caplog, monkeypatch, worker_errors,
                                                                  tmp_path):
    from pet.agent_link.channel_dialog import DshChannelDialog
    from tests.test_agent_link_dsh_channel_ui import _write_endpoint

    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    _write_endpoint(profile, 4321)
    gate = _Gate()

    class _Client:
        def events(self, stop, *, idle_sleep=0.5, since=0):   # pragma: no cover - 不会走到
            return iter(())

        def close_active(self) -> None:
            pass

    def slow_factory(profile_arg, *, timeout=4.0):
        gate.entered.set()
        gate.release.wait(WAIT_S)
        return _Client()

    # 线程是构造期就起的（`_refresh_status` → `_maybe_start_stream`），所以先量基线
    # 再造弹窗，否则"这一次起的那根线程"这个判据看不见它。
    before = set(threading.enumerate())
    dialog = DshChannelDialog(profiles=lambda: [profile], client_factory=slow_factory)
    assert gate.entered.wait(WAIT_S), "worker 没有进入订阅"
    worker = _worker_since(before)

    try:
        shell = _destroy(dialog)
        del dialog
        gc.collect()
        assert shell() is None, (
            "弹窗的 Python 壳仍被 worker 帧持有（target 是弹窗的绑定方法）：线程收尾时"
            "最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口（接收方没了就该收线）"
    _assert_dropped([r.getMessage() for r in caplog.records], "外部对话")


# --------------------------------------------------------------- 3 / 4. 分件下载
def _profile_part():
    from pet import pack_download as pd

    return pd.Part(name="core", urls=("https://cdn.jsdelivr.net/x",),
                   bytes=1024, sha256="a" * 64)


def _slow_download(gate: _Gate, archive):
    """替身 `pd.download_part`：停在调用中间，放行后交出一个（空）压缩包。"""

    def download(part, target_dir, *, cancel=None, progress=None):
        gate.entered.set()
        gate.release.wait(WAIT_S)
        assert cancel is None or callable(cancel)
        archive.touch()
        return archive

    return download


@pytest.mark.parametrize("which", ["single", "batch"])
def test_a_deleted_downloader_is_not_held_by_its_worker(qt_app, caplog, monkeypatch, worker_errors,
                                                       tmp_path, which):
    from pet import character_packs_page as page

    target = tmp_path / "packs"
    target.mkdir()
    archive = tmp_path / "core.zip"
    gate = _Gate()
    monkeypatch.setattr(page.pd, "download_part", _slow_download(gate, archive))
    monkeypatch.setattr(page.pd, "install_part", lambda path, root: {"clips": 1})

    part = _profile_part()
    widget = (page._Downloader(part, target)
              if which == "single" else page._BatchDownloader(
                  type("Pack", (), {"id": "shenshen"})(), (part,), target))
    before = set(threading.enumerate())
    widget._start()
    assert gate.entered.wait(WAIT_S), "worker 没有进入下载"
    worker = _worker_since(before)

    try:
        shell = _destroy(widget)
        del widget
        gc.collect()
        assert shell() is None, (
            "下载控件的 Python 壳仍被 worker 帧持有（target 是它的绑定方法）：线程收尾时"
            "最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口"
    _assert_dropped([r.getMessage() for r in caplog.records], "下载结局")


# --------------------------------------------------------------- 5. 现代设置页
def test_a_deleted_ai_settings_page_is_not_held_by_the_probe_worker(qt_app, caplog, monkeypatch, worker_errors,
                                                                   tmp_path):
    from pet.chat.ai_settings_page import _AiSettingsPage

    gate = _Gate()

    def slow_test_connection(config, *, timeout=10.0):
        gate.entered.set()
        gate.release.wait(WAIT_S)
        return True, "连接成功"

    page = _AiSettingsPage(Config(tmp_path))
    # 直接换掉这个注入口（不走 monkeypatch：它会把页面本身记进撤销栈，页面就永远
    # 死不掉，这条用例也就永远看不出 worker 是不是持有者）。
    page._test_connection = slow_test_connection
    before = set(threading.enumerate())
    page._run_test()
    assert gate.entered.wait(WAIT_S), "worker 没有进入连接测试"
    worker = _worker_since(before)

    try:
        shell = _destroy(page)
        del page
        gc.collect()
        assert shell() is None, (
            "设置页的 Python 壳仍被 worker 帧持有（target 是页面的绑定方法）：线程收尾时"
            "最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口"
    _assert_dropped([r.getMessage() for r in caplog.records], "连接测试结局")


# --------------------------------------------------------------- 6. 经典设置窗
def test_a_deleted_chat_settings_dialog_is_not_held_by_the_probe_worker(qt_app, caplog, monkeypatch, worker_errors,
                                                                      tmp_path):
    import pet.chat.settings_dialog as sd

    gate = _Gate()

    def slow_test_connection(config, *, timeout=10.0):
        gate.entered.set()
        gate.release.wait(WAIT_S)
        return True, "连接成功"

    monkeypatch.setattr(sd, "test_connection", slow_test_connection)
    dialog = sd.ChatSettingsDialog(Config(tmp_path))
    before = set(threading.enumerate())
    dialog._run_test()
    assert gate.entered.wait(WAIT_S), "worker 没有进入连接测试"
    worker = _worker_since(before)

    try:
        shell = _destroy(dialog)
        del dialog
        gc.collect()
        assert shell() is None, (
            "设置对话框的 Python 壳仍被 worker 帧持有（target 是它的绑定方法）：线程收尾"
            "时最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口"
    _assert_dropped([r.getMessage() for r in caplog.records], "连接测试结局")


# --------------------------------------------------------------- 7. 截图问答
def test_a_deleted_screen_ask_dialog_is_not_held_by_the_ask_worker(qt_app, caplog, worker_errors):
    from tests.test_screen_capture_ask_dialog import (
        _Factory,
        _FakeConversation,
        _VisionConfig,
        _dialog,
        _image,
    )
    from pet.screen_capture.ask_dialog import ScreenAskDialog

    gate = _Gate()

    class _SlowConversation(_FakeConversation):
        def ask(self, text: str) -> str:
            gate.entered.set()
            gate.release.wait(WAIT_S)
            return super().ask(text)

    factory = _Factory(cls=_SlowConversation)
    dialog = ScreenAskDialog(_VisionConfig(), style="light", conversation_factory=factory)
    dialog.start_with_image(_image())
    before = set(threading.enumerate())
    assert dialog.send_current() is True
    assert gate.entered.wait(WAIT_S), "worker 没有进入问话"
    worker = _worker_since(before)

    try:
        shell = _destroy(dialog)
        del dialog
        gc.collect()
        assert shell() is None, (
            "截图问答浮窗的 Python 壳仍被 worker 帧持有（target 是它的绑定方法）：线程"
            "收尾时最后一次释放会落在工作线程上")
        assert worker.is_alive(), "前置条件：worker 此时仍应在跑"
    finally:
        with caplog.at_level(logging.INFO, logger=LOG_NAME):
            gate.release.set()
            worker.join(WAIT_S)
    assert not worker.is_alive(), "worker 没有收口"
    _assert_dropped([r.getMessage() for r in caplog.records], "截图问答结局")


# --------------------------------------------------------------- 投递口本身
def test_a_live_owner_still_receives_the_outcome(qt_app):
    """另一端：属主还在时结局照常送达（收口不许把这条正常路一起关掉）。"""

    class _Host(QWidget):
        posted = Signal(object)

    host = _Host()
    port = offthread.ResultPort(host)
    received: list = []
    port.posted.connect(received.append)
    try:
        assert offthread.deliver(port.port(), ("payload",), what="测试结局") is True
        qt_app.processEvents()
        assert received == [("payload",)]
    finally:
        port.deleteLater()
        host.deleteLater()
        # 逐个对象定向派发（投递口是宿主的子女，先摘口再摘宿主）
        for obj in (port, host):
            if shiboken6.isValid(obj):
                QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)


def test_the_channel_worker_never_receives_the_dialog(qt_app, tmp_path):
    """外部对话的 worker 实参里只有一个 profile、一个工厂、一个 Event 和一个投递口。"""
    from pet.agent_link.channel_dialog import DshChannelDialog
    from tests.test_agent_link_dsh_channel_ui import _write_endpoint

    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    _write_endpoint(profile, 4321)
    captured: list = []

    class _Client:
        def events(self, stop, *, idle_sleep=0.5, since=0):
            return iter(())

        def close_active(self) -> None:
            pass

    def factory(profile_arg, *, timeout=4.0):
        return _Client()

    original = threading.Thread

    class _Stop(Exception):
        pass

    def spy(**kwargs):
        captured.append(kwargs)
        raise _Stop

    dialog = DshChannelDialog(profiles=lambda: [profile], client_factory=factory)
    try:
        # 触发一次订阅（`__init__` 已经起过一根；这里把线程换成记录器再走一遍）
        dialog._stop_stream()
        threading.Thread = spy
        try:
            with pytest.raises(_Stop):
                dialog._maybe_start_stream()
        finally:
            threading.Thread = original
        assert len(captured) == 1, captured
        args = captured[0]["args"]
        target = captured[0]["target"]
        assert getattr(target, "__self__", None) is None, (
            f"worker 的目标是绑定方法（属主 {type(getattr(target, '__self__', None))}）："
            "线程帧因此握住了 QObject")
        assert len(args) == 4, args
        assert callable(args[3]) and getattr(args[3], "__self__", None) is None, (
            "第四件必须是投递口（记号句柄），不是弹窗或跳板的绑定方法")
    finally:
        dialog.close()
        _destroy(dialog)


__all__ = [name for name in dir() if name.startswith("test_")]
