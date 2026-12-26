# -*- coding: utf-8 -*-
"""执行确认卡的线程边界：协调器帧里不许挂 dialog，卡没了就丢弃并留一条记录。

现场（`pet/chat/exec_confirm.py` 的 `_Pending.dialog`）：`_present` 在 GUI 线程建出卡
之后，把 **QDialog 引用写进了协调器线程 `ask()` 帧正握着的那个 `pending`**。用户关掉卡
之后 `finished -> deleteLater` 删掉的是 C++ 对象，Python 壳却还挂在协调器帧上——
`ask()` 一返回，最后一次 Python 释放就发生在协调器线程上，QDialog 的析构随之落在
非 GUI 线程（`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

本文件钉三条（全用 `Event` / `wait` 与事件泵，不 sleep 赌时序）：

1. 卡在 GUI 线程上销毁之后，它的 Python 壳必须已经死掉（不是"等协调器退了才碰巧释放"
   ——那正是本缺陷本身）；
2. 协调器帧里的 `_Pending` 只有纯 Python（一个 QObject 都没有）；
3. 卡已经不在了 → 迟到的关闭请求丢弃并留一句；投递口没了 → 按不可展示收场。
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import time
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, QThread, QTimer
from PySide6.QtWidgets import QApplication

from pet.agent_exec.confirm import ConfirmDeadline, ConfirmPresentation, risk_lines_for
from pet.chat import exec_confirm as ui

LOG_NAME = "pet.chat.exec_confirm"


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


def _drain_frame(app) -> None:
    """跑一拍真实事件循环：DeferredDelete 在循环返回时结算（不 sleep、不睡等）。"""
    loop = QEventLoop()
    QTimer.singleShot(0, loop.quit)
    loop.exec()
    app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)


def _presentation(**overrides) -> ConfirmPresentation:
    values = dict(
        request_id="req-life",
        recipe_id="py_run_file",
        effective_tier=2,
        argv_display=("python.exe", "-B", "run.py"),
        cwd_role="workspace_root",
        timeout_s=60,
        title="确认执行",
    )
    values.update(overrides)
    values.setdefault("risk_lines", risk_lines_for(int(values["effective_tier"])))
    return ConfirmPresentation(**values)


def _ask(broker, presentation, box: dict, *, digest="digest-life", timeout_s=5.0) -> threading.Thread:
    def target() -> None:
        box["decision"] = broker.ask(
            presentation,
            request_digest=digest,
            window=ConfirmDeadline(timeout_s),
            on_shown=lambda: None,
        )

    thread = threading.Thread(target=target, daemon=True, name="coordinator-ask")
    thread.start()
    return thread


@pytest.fixture
def surface(monkeypatch):
    """登记本次建出的卡，以及协调器交给 GUI 的那一份 `_Pending`（**弱引用**）。

    `_Pending` 必须只按弱引用记：它正是被测的那种"线程帧里的载荷"，用例自己握一份
    强引用就会把卡的 Python 壳钉住，缺陷那条断言于是永远为真。

    `_Bridge._on_show` 必须在 `QtConfirmBroker()` **之前**替换：bridge 在构造期把
    `self._on_show` 连上 `show_requested`，连的是当时那个绑定方法。
    """
    created: list = []
    seen: list = []
    real_dialog = ui.ExecConfirmDialog
    real_on_show = ui._Bridge._on_show

    class _Tracked(real_dialog):
        def __init__(self, presentation, *, digest_hint, parent=None):
            super().__init__(presentation, digest_hint=digest_hint, parent=parent)
            created.append(self)

    def _on_show(self, pending):
        seen.append(weakref.ref(pending))
        return real_on_show(self, pending)

    monkeypatch.setattr(ui, "ExecConfirmDialog", _Tracked)
    monkeypatch.setattr(ui._Bridge, "_on_show", _on_show)
    return created, seen


def test_a_card_destroyed_from_the_gui_side_leaves_nothing_behind(qt_app, surface, caplog):
    """卡被 GUI 侧销毁（父窗带走 / 直接 deleteLater，**不走 finished**）之后：

    * 登记表必须已经摘掉它（改前只在 `finished` 上摘，这条路径下它会永远留在
      `_dialogs` 里，`dialog_for()` 从此一直返回一个已销毁的壳）；
    * 谁都不许再握着它的 Python 壳——协调器帧里那份 `_Pending` 尤其不许。

    这条路径正是"最后一次释放发生在哪根线程上"的现场：卡在 GUI 线程销毁后，只要还有一份
    引用挂在协调器线程上，释放（以及随之而来的 C++ 析构）就落在那根线程上。
    """
    created, seen = surface
    caplog.set_level(logging.INFO, logger=LOG_NAME)
    broker = ui.QtConfirmBroker()
    box: dict = {}
    thread = _ask(broker, _presentation(), box, timeout_s=0.4)
    try:
        assert _pump(qt_app, lambda: bool(created)), "确认卡没建出来"
        dialog = created.pop()
        destroyed_on: list = []
        dialog.destroyed.connect(  # noqa: SLF001 - 只记"析构发生在哪根线程"
            lambda *_args: destroyed_on.append(QThread.currentThread()))
        wrapper = weakref.ref(dialog)
        assert thread.is_alive(), "前置条件：协调器应当正卡在这张卡上"

        dialog.deleteLater()
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(dialog) is False, "前置条件：卡的 C++ 对象应当已经销毁"
        del dialog

        assert destroyed_on == [qt_app.thread()], (
            "析构必须发生在 GUI 线程：实际 %r" % (destroyed_on,)
        )
        assert broker.dialog_for("req-life") is None, (
            "卡已经销毁，登记表却还挂着它：`destroyed` 上没有摘登记"
        )
        assert wrapper() is None, (
            "卡在 GUI 线程上销毁之后，它的 Python 壳仍被协调器帧（`_Pending.dialog`）持有："
            "协调器一返回，最后一次释放就落在协调器线程上，QDialog 随即在非 GUI 线程里析构"
        )
        assert thread.is_alive(), "前置条件：协调器此时仍应在飞（否则测的是收尾）"
    finally:
        thread.join(10.0)
    assert not thread.is_alive(), "协调器没有收口"
    assert box["decision"].decision == ui.DECISION_EXPIRED, "卡没了 → 等到期末按过期收口"
    notes = lambda: [record.getMessage() for record in caplog.records if record.name == LOG_NAME]  # noqa: E731
    # 关门请求是 queued 到 GUI 线程的；join 期间 GUI 线程被占着，所以这里再泵一拍。
    assert _pump(qt_app, lambda: any("丢弃" in note for note in notes()), timeout=5.0), (
        f"卡没了之后的关门请求应当被丢弃并留下记录：{notes()}"
    )


def test_the_card_survives_until_the_gui_thread_own_delivery(qt_app, surface):
    """收口顺序：`close()` → 协调器返回 → 才轮到 GUI 线程那一拍销毁。

    协调器返回之后卡的壳仍由 GUI 侧持有，是"谁拥有这个 QObject"的可观测形状；改前它靠
    的是 `start_countdown` 里那条 `QTimer` 闭包（C++ 侧持环）意外钉住，不是登记表。
    """
    created, _seen = surface
    broker = ui.QtConfirmBroker()
    box: dict = {}
    thread = _ask(broker, _presentation(), box)
    assert _pump(qt_app, lambda: bool(created)), "确认卡没建出来"
    dialog = created.pop()
    wrapper = weakref.ref(dialog)
    dialog.close()          # finished → 协调器拿到 cancelled
    del dialog
    thread.join(10.0)
    assert not thread.is_alive(), "协调器没有收口"
    assert box["decision"].decision == ui.DECISION_CANCELLED

    alive = wrapper()
    assert alive is not None, "协调器返回之后卡的壳就没了：最后一次释放落在了协调器线程上"
    QCoreApplication.sendPostedEvents(alive, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(alive) is False, "前置条件：卡的 C++ 对象应当已经销毁"
    del alive
    assert wrapper() is None, "销毁之后仍有人（协调器/登记表）握着这张卡的壳"
    assert broker.dialog_for("req-life") is None


def test_the_pending_a_coordinator_holds_carries_no_qt_object(qt_app, surface):
    """协调器帧里那份载荷必须是纯 Python：一个 QWidget/QDialog 都不许挂。"""
    created, seen = surface
    broker = ui.QtConfirmBroker()
    box: dict = {}
    thread = _ask(broker, _presentation(), box)
    try:
        assert _pump(qt_app, lambda: bool(created) and bool(seen)), "确认卡没建出来"
        pending = seen[0]()
        assert pending is not None, "前置条件：协调器应当正握着一份在飞的载荷"
        assert "dialog" not in vars(pending), (
            "协调器的 `_Pending` 里仍挂着 dialog：最后一次释放因此交给协调器线程"
        )
        qt_values = [name for name, value in vars(pending).items() if isinstance(value, QObject)]
        assert not qt_values, f"协调器的载荷里出现了 Qt 对象：{qt_values}"
    finally:
        broker.close("req-life", ui.DECISION_DENY)
        thread.join(10.0)
    assert box["decision"].decision == ui.DECISION_DENY


def test_a_late_close_after_the_card_is_gone_is_dropped_with_a_note(qt_app, surface, caplog):
    """GUI 线程按 request_id 找回卡；找不回来 → 丢弃并留一句，不静默。"""
    created, seen = surface
    caplog.set_level(logging.INFO, logger=LOG_NAME)
    broker = ui.QtConfirmBroker()
    box: dict = {}
    thread = _ask(broker, _presentation(), box)
    try:
        assert _pump(qt_app, lambda: bool(created)), "确认卡没建出来"
        created.pop().close()
        assert _pump(qt_app, lambda: broker.dialog_for("req-life") is None), "卡没有被摘登记"
        broker._close_dialog("req-life")  # noqa: SLF001 - 生产路径的关门请求
        notes = [record.getMessage() for record in caplog.records if record.name == LOG_NAME]
        assert any("丢弃" in note for note in notes), f"迟到关闭没有留下记录：{notes}"
    finally:
        thread.join(10.0)
    assert not thread.is_alive()


def test_a_destroyed_bridge_means_no_surface_instead_of_a_raise(qt_app):
    """投递口属主（bridge）已销毁：`ask()` 按不可展示收场，不把 RuntimeError 抛进协调器。"""
    broker = ui.QtConfirmBroker()
    bridge = broker._bridge  # noqa: SLF001 - 生产路径的投递属主
    assert bridge is not None
    bridge.deleteLater()
    QCoreApplication.sendPostedEvents(bridge, QEvent.Type.DeferredDelete)
    assert shiboken6.isValid(bridge) is False
    decision = broker.ask(
        _presentation(request_id="req-gone"),
        request_digest="d",
        window=ConfirmDeadline(1.0),
        on_shown=lambda: None,
    )
    assert decision.decision == ui.DECISION_NO_SURFACE


def test_the_bridge_dies_on_the_gui_thread_when_the_coordinator_releases_the_broker(qt_app):
    """协调器线程仍握着 `ask()` 的帧（broker + 投递口）时，bridge 的析构也不许落在那里。

    旧实现：`_Bridge` 无父，`qt_delivery.channel(self._bridge, …)` 的闭包**强持有**它。
    面板关窗把 broker 从 GUI 侧摘掉之后，最后几份引用都在协调器线程的帧里——协调器一
    返回，QObject 的 C++ 析构就落在那根线程上（`pet/qt_delivery.py` 记的那族
    `0xC0000005` / `0xC0000374`）。修后：bridge 挂在 GUI 侧宿主上，broker 只是弱引用；
    broker 没了就把 bridge 交回 GUI 线程 `deleteLater()`，协调器那一拍只留纯数据。
    """
    broker = ui.QtConfirmBroker()
    bridge = broker._bridge            # noqa: SLF001 - 被测的投递属主
    post_show = broker._post_show      # noqa: SLF001 - 协调器帧里那一份（真实形状）
    post_close = broker._post_close    # noqa: SLF001
    assert bridge is not None and post_show is not None and post_close is not None
    gui = threading.current_thread().name
    destroyed_on: list = []
    bridge.destroyed.connect(lambda *_a: destroyed_on.append(threading.current_thread().name))
    wrapper = weakref.ref(bridge)

    holder: dict = {}
    entered, gate = threading.Event(), threading.Event()
    outcome: dict = {}
    seed = {"broker": broker, "post_show": post_show, "post_close": post_close}

    def coordinator() -> None:
        # `ask()` 是一整段方法调用：它的帧握着 broker（→ bridge / 投递口）。
        holder.update(seed)
        entered.set()
        if not gate.wait(10.0):
            outcome["released"] = "屏障没有被放行"
            return
        holder.pop("broker", None)
        gc.collect()
        try:
            holder.pop("post_close")(ui._CloseRequest("req-late"))
        except Exception as failure:  # noqa: BLE001 - 迟到投递绝不许把异常抛进协调器
            outcome["late"] = repr(failure)
        # 协调器是最后一个持有者：旧实现里 broker↔bridge 的环就在这里被 GC 收，
        # C++ 析构也就落在这根线程上。
        holder.pop("post_show", None)
        gc.collect()

    thread = threading.Thread(target=coordinator, name="coordinator-holder", daemon=True)
    thread.start()
    assert entered.wait(10.0), "协调器没有拿着 broker 停下来"

    # 面板关窗：GUI 侧放手；此刻 broker 仍由协调器帧持有，bridge 不许提前销毁。
    seed.clear()
    del broker, bridge, post_show, post_close
    gc.collect()
    assert destroyed_on == [], "协调器还在用，GUI 侧放手不该销毁 bridge"

    gate.set()
    thread.join(10.0)
    assert not thread.is_alive(), "协调器没有收口"
    assert outcome.get("late") is None, (
        f"投给已销毁属主的口把异常抛进了协调器：{outcome}")

    # 跑一拍真实事件循环：投递排空点 + 桥的 DeferredDelete 都在循环返回时结算
    # （`processEvents()` 不处理 DeferredDelete；也不用进程级 `sendPostedEvents(None, …)`，
    # 那会把别的测试遗留的删除任务引爆到本用例里）。
    _drain_frame(qt_app)
    assert destroyed_on == [gui], (
        f"bridge 的析构落在 {destroyed_on}，不是 GUI 线程：协调器帧里的闭包成了最后一个"
        "持有者")
    assert wrapper() is None, "bridge 在 GUI 线程销毁之后，wrapper 仍被协调器/登记表握着"
