# -*- coding: utf-8 -*-
"""目标自动续作的后台读：worker 只拿记号，`pending`（含接线层 → 面板）留在 GUI 侧。

改前的形状是 `run_action(bind, lambda result, error: self._deliver_bound(pending, ...))`：
那个 lambda 捕获 `self`（`GoalAutocontinue`，QObject，另一头就是面板控件），于是 worker 帧
间接握住面板——面板先销毁、worker 后收口时，wrapper 的最后一次释放落在非 GUI 线程上
（`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

现在的形状：投递口 `_hop`（`offthread.ResultPort`）+ 一个整数记号；`pending` 留在
`self._requests` 里，只有 GUI 线程按记号找回。**这一组用例只看这一层**（真的跑一遍
引擎的用例在 `tests/test_assistant_goal_autocontinue.py`，它要构建出来的 pet-harness）。
"""

from __future__ import annotations

import logging
import os
import types
from functools import partial

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import goal_autocontinue as mod  # noqa: E402


def _qapp():
    app = QApplication.instance()
    return app if app is not None else QApplication([])


class _Panel(QWidget):
    """只提供控制器用到的那几面（QObject 父、事件过滤器、配置读口）。"""

    def __init__(self) -> None:
        super().__init__()
        self.config = types.SimpleNamespace()
        self._harness_lane = None


def test_the_goal_read_hands_the_worker_a_token_not_the_controller(monkeypatch, caplog):
    _qapp()
    panel = _Panel()
    controller = mod.GoalAutocontinue(panel)
    client = object()
    captured: list = []
    monkeypatch.setattr(mod, "enabled", lambda config: True)
    monkeypatch.setattr(
        mod, "goal_connection", lambda owner: types.SimpleNamespace(client=lambda: client))
    monkeypatch.setattr(mod, "run_action", lambda call, on_result: captured.append(on_result))

    controller._follow("goal:1", object(), object(), client, 1)

    assert len(captured) == 1, captured
    on_result = captured[0]
    assert isinstance(on_result, partial), on_result
    assert on_result.func is mod._post_outcome, (
        "worker 的回调必须是模块级函数（绑定方法/闭包会把控制器带进线程帧）", on_result.func)
    post, kind, token = on_result.args
    assert callable(post) and kind == mod.KIND_READ and isinstance(token, int), on_result.args
    assert not any(isinstance(arg, mod.GoalAutocontinue) for arg in on_result.args), on_result.args
    assert controller._requests[token] is controller._pending, (
        "pending 必须留在 GUI 侧那张表里：worker 只认这个整数")

    landed: list = []
    monkeypatch.setattr(controller, "_advance", lambda *args: landed.append(args))
    controller._on_posted((mod.KIND_READ, token, "reply", ""))
    assert len(landed) == 1, "这一次结局没有落地"
    assert landed[0][0] is controller._pending and landed[0][1:] == ("reply", ""), landed
    assert token not in controller._requests, "落地之后记号必须摘掉，不留悬挂的一项"

    with caplog.at_level(logging.INFO, logger=mod.log.name):
        controller._on_posted((mod.KIND_READ, token, "late", ""))
    assert len(landed) == 1, "记号已经摘掉的那一次不许再落地"
    assert any("丢弃" in record.getMessage() for record in caplog.records), (
        [record.getMessage() for record in caplog.records])
