# -*- coding: utf-8 -*-
"""在 GUI 线程上把一次阻塞 RPC/读盘交给短命 worker，并让事件循环持续运转。

调用方拿到的返回值/异常与原地调用一致；只有线程归属和事件循环可用性改变。
非 GUI 线程、没有 QApplication 或**尚未加载 Qt** 时原地执行（headless 与纯逻辑测试
不受影响，并且 headless 路径不会为此 import PySide6）。
"""
from __future__ import annotations

import sys
import threading


def on_gui_thread() -> bool:
    core = sys.modules.get("PySide6.QtCore")
    widgets = sys.modules.get("PySide6.QtWidgets")
    if core is None or widgets is None:
        return False
    try:
        app = widgets.QApplication.instance()
        return app is not None and core.QThread.currentThread() == app.thread()
    except Exception:  # noqa: BLE001 - 没有可用 Qt 应用就没有 GUI 线程
        return False


def run(work, *, name: str = "assistant-rpc"):
    """在 worker 上跑完 ``work`` 再把结果/异常交回 GUI 线程。"""
    if not on_gui_thread():
        return work()
    from PySide6.QtWidgets import QApplication

    from .. import prepare_wait

    box: dict = {}
    done = threading.Event()

    def execute() -> None:
        try:
            box["value"] = work()
        except BaseException as error:  # noqa: BLE001 - 原样交回调用线程
            box["error"] = error
        finally:
            done.set()

    threading.Thread(target=execute, name=name, daemon=True).start()
    job = {"done": done, "progress": None, "loop": None}
    while not done.is_set():
        finished = prepare_wait.await_completion(
            job, interrupt=lambda: "", stall=None,
            owner=QApplication.instance(), on_stall=lambda: None)
        if done.is_set():
            break
        if finished:
            continue
        # 事件循环在 worker 未完成时提前退出（例如应用收尾）：不能把未完成当成
        # 返回值 None，等完成事件落地后再按原调用语义返回/重抛。
        done.wait()
        break
    if "error" in box:
        raise box["error"]
    return box.get("value")


__all__ = ["on_gui_thread", "run"]
