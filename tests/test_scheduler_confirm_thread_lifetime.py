# -*- coding: utf-8 -*-
"""确认卡的线程边界：worker 帧里不许挂 dialog，卡没了就丢弃并留一条记录。

现场（`pet/scheduler/create_confirm.py` 的 `_Pending.dialog`）：`_present` 在 GUI 线程
建出卡之后，把 **QDialog 引用写进了 worker 的 `confirm()` 帧正握着的那个 `pending`**。
用户关掉卡（或父窗销毁把它带走）之后，`WA_DeleteOnClose` 已经把 C++ 对象删掉，Python
壳却还挂在 worker 帧上——`confirm()` 一返回，最后一次 Python 释放就发生在 worker 线程
上，QDialog 的析构随之落在非 GUI 线程（`pet/qt_delivery.py` 记的那族
`0xC0000005` / `0xC0000374`）。

本文件钉三条（全用 `Event` / `join` / 事件泵，不 sleep）：

1. worker 还在飞时把卡从 GUI 侧销毁，卡的 Python 壳必须已经在 GUI 线程上死掉
   （不是"等 worker 退了才碰巧释放"——那正是本缺陷本身）；
2. worker 帧里的 `_Pending` 只有纯 Python（一个 QObject 都没有）；
3. 卡还在 → 关闭请求按 token 找回当前那张并关掉；卡已经不在了 → 丢弃并留一句。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pet.scheduler import create_confirm

LOG_NAME = "pet.scheduler.create_confirm"


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump_until(predicate, timeout_s: float = 5.0) -> bool:
    """泵事件直到条件成立（跨线程那一段靠它推进，不用固定 sleep）。"""
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        if predicate():
            return True
        QTest.qWait(10)
    return bool(predicate())


def _card(**overrides) -> dict:
    card = {
        "title": "开会",
        "human_schedule": "一次性：周五 12:10",
        "next": [],
        "action": "提醒：该开会了",
        "tier": "纯提醒",
        "absent_policy": "暂存",
        "timeout_s": 40,
    }
    card.update(overrides)
    return card


@pytest.fixture
def surface(monkeypatch):
    """登记本次建出的卡与 worker 交给 GUI 的那一份 `_Pending`。

    `_Bridge._on_show` 必须在 `QtScheduleConfirm()` **之前**替换：bridge 在构造期
    把 `self._on_show` 连上 `show_requested`，连的是当时那个绑定方法。
    """
    created: list = []
    seen: list = []
    real_dialog = create_confirm.ScheduleConfirmDialog
    real_on_show = create_confirm._Bridge._on_show

    class _Tracked(real_dialog):
        def __init__(self, card, *, parent=None):
            super().__init__(card, parent=parent)
            created.append(self)

    def _on_show(self, pending):
        seen.append(pending)
        return real_on_show(self, pending)

    monkeypatch.setattr(create_confirm, "ScheduleConfirmDialog", _Tracked)
    monkeypatch.setattr(create_confirm._Bridge, "_on_show", _on_show)
    return created, seen


def _start_confirm(confirmer, box: dict, card: dict) -> threading.Thread:
    def _worker() -> None:
        box["decision"] = confirmer.confirm(card)

    thread = threading.Thread(target=_worker, name="confirm-card", daemon=True)
    thread.start()
    return thread


def test_destroying_the_card_while_the_worker_waits_frees_the_wrapper_on_the_gui_thread(
    qt_app, surface, caplog
):
    created, seen = surface
    caplog.set_level(logging.INFO, logger=LOG_NAME)
    confirmer = create_confirm.QtScheduleConfirm()
    box: dict = {}
    thread = _start_confirm(confirmer, box, _card(timeout_s=0.3))
    try:
        assert _pump_until(lambda: bool(created)), "确认卡没建出来"
        dialog = created.pop()
        wrapper = weakref.ref(dialog)
        assert thread.is_alive(), "前置条件：worker 应当正卡在这张卡上"
        assert seen and seen[0].shown.is_set(), "前置条件：卡应当已经展示（shown 已置位）"

        # 与 `tests/test_scheduler_panel_thread_lifetime.py` 同一收口顺序：
        # deleteLater → 对这个对象定向派发 DeferredDelete（不碰共享队列）。
        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(dialog) is False, "前置条件：卡的 C++ 对象应当已经销毁"
        del dialog
        assert wrapper() is None, (
            "卡在 GUI 线程上销毁之后，它的 Python 壳仍被 worker 帧持有：`confirm()` 返回时"
            "最后一次释放会落在 worker 线程上，QDialog 就在非 GUI 线程里析构"
        )
        assert thread.is_alive(), "前置条件：worker 此时仍应在飞（否则本断言测的是收尾，不是线程边界）"
    finally:
        thread.join(10.0)
    assert not thread.is_alive(), "worker 没有收口"
    assert box.get("decision") == create_confirm.DECISION_EXPIRED

    def _notes() -> list[str]:
        return [record.getMessage() for record in caplog.records if record.name == LOG_NAME]

    assert _pump_until(lambda: any("丢弃" in note for note in _notes()), 5.0), (
        f"卡已经不在，迟到的关闭请求应当被丢弃并留下记录：{_notes()}"
    )


def test_the_pending_a_worker_holds_carries_no_qt_object(qt_app, surface):
    """worker 帧里那份载荷必须是纯 Python：一个 QWidget/QDialog 都不许挂。"""
    created, seen = surface
    confirmer = create_confirm.QtScheduleConfirm()
    box: dict = {}
    thread = _start_confirm(confirmer, box, _card())
    try:
        assert _pump_until(lambda: bool(created) and bool(seen)), "确认卡没建出来"
        pending = seen[0]
        assert "dialog" not in vars(pending), (
            "worker 的 `_Pending` 里仍挂着 dialog：最后一次释放因此交给 worker 线程"
        )
        qt_values = [
            name for name, value in vars(pending).items() if isinstance(value, QObject)
        ]
        assert not qt_values, f"worker 的载荷里出现了 Qt 对象：{qt_values}"
        QTest.keyClick(created[0], Qt.Key.Key_Escape)  # Esc = 保留任务（拒绝）
        assert _pump_until(lambda: not thread.is_alive(), 10.0), "worker 没有收口"
    finally:
        thread.join(10.0)
    assert box.get("decision") == create_confirm.DECISION_DENY


def test_a_close_request_finds_the_live_card_and_closes_it(qt_app, surface):
    """GUI 线程按 token 找回当前那张卡：关闭请求落在这一张上，而不是别的窗口。"""
    created, seen = surface
    confirmer = create_confirm.QtScheduleConfirm()
    box: dict = {}
    thread = _start_confirm(confirmer, box, _card())
    try:
        assert _pump_until(lambda: bool(created) and bool(seen)), "确认卡没建出来"
        dialog = created[0]
        assert dialog.isVisible(), "前置条件：这张卡得真在屏幕上"
        confirmer._bridge.close_requested.emit(seen[0])  # noqa: SLF001 - 生产路径的关门请求
        assert _pump_until(
            lambda: not shiboken6.isValid(dialog) or not dialog.isVisible(), 5.0
        ), "关闭请求没有找到这张卡"
        assert _pump_until(lambda: not thread.is_alive(), 10.0), "worker 没有收口"
    finally:
        thread.join(10.0)
    assert box.get("decision") == create_confirm.DECISION_DENY
