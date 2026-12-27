# -*- coding: utf-8 -*-
"""子任务的**实时进度**：展开一行才订阅 child 自己的事件流，收起/销毁就退订。

判据来自 FEIYU §16.7：页内持续进度只能来自 child 自己的事件流（服务端只把事件推给
`(sessionId, branchId)` 都匹配的订阅者），不许用父回合的输出冒充，也不许加全局轮询。

这一批钉的是接线本身：
* 展开前一声不响，展开后**只订一次**；
* 收起、换 child、控件销毁都退订（订阅数回基线，不留常驻订阅）；
* 实时那一句真的上屏，收起就清掉（不留屏幕上的旧话）；
* 老服务端没有 `childIdentity` 时**不订**，界面也不出现"像在实时更新"的假象。
"""

from __future__ import annotations

import os
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from tests.assistant_qt_support import wait_for_qt  # noqa: E402

_APP: list = []


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


def _spawn_row(task_id: str = "task:7-0001", *, turn_id: str = "turn:t1") -> dict:
    """父回合里那条 `task.spawn` 投影行（`pet-tools` 自己的产出格式）。"""
    return {
        "tool_name": "task.spawn",
        "summary": ("child %s is spawned (2 request(s) reserved, "
                    "600000 ms wall clock, 300000 ms tool time)" % task_id),
        "outcome": "succeeded",
        "operation_id": "op-spawn-" + task_id.rsplit("-", 1)[-1],
        "turn_id": turn_id,
    }


def _rows():
    from pet.assistant import task_tree

    return task_tree.fold([_spawn_row()])


def _view_with_identity(session: str = "session:child", branch: str = "branch:child"):
    """`task.read` 的答案：带 child 自己的身份（新服务端）。"""
    return types.SimpleNamespace(
        tool_calls=(), tool_calls_known=True, tool_time_spent_ms=0,
        tool_calls_truncated=False, child_identity=(session, branch))


def _view_without_identity():
    """老服务端的答案：没有 `childIdentity`。"""
    return types.SimpleNamespace(
        tool_calls=(), tool_calls_known=True, tool_time_spent_ms=0,
        tool_calls_truncated=False)


class _LiveFactory:
    """一个假的订阅口：记下被订过几次、退订过几次，并能把一行文本推进来。"""

    def __init__(self, *, identity=None) -> None:
        self.views: list = []
        self.unsubscribed = 0
        self.callbacks: list = []
        self._identity = identity

    def __call__(self, view, on_text):
        self.views.append(view)
        self.callbacks.append(on_text)

        def teardown() -> None:
            self.unsubscribed += 1

        return teardown

    def push(self, text: str) -> None:
        for callback in list(self.callbacks):
            callback(text)


def _panel_row(*, child_reader_view, child_live=None):
    from pet.assistant import task_tree_view

    _qapp()
    host = QWidget()
    panel = task_tree_view.SubtaskPanel(host, child_reader=lambda task_id: child_reader_view,
                                        child_live=child_live)
    panel.show_rows(_rows())
    row = panel.row_widgets()[0]
    return host, panel, row


def _expand_and_wait(row):
    """展开这一行，并真等到 `task.read` 的回音落地（先挂信号再动手）。"""
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def stop(*_args):
        loop.quit()

    row.childReadResolved.connect(stop)
    timer.start(20_000)
    try:
        row.toggle()
        loop.exec()
    finally:
        timer.stop()
        row.childReadResolved.disconnect(stop)


# ============================================================ 展开才订阅
def test_a_row_subscribes_to_its_child_stream_only_when_expanded():
    live = _LiveFactory()
    _host, _panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    assert live.views == [], "还没展开就订上了：那是一条常驻订阅"

    _expand_and_wait(row)

    assert len(live.views) == 1, f"展开一次应该只订一次，实际 {len(live.views)}"
    assert row.live_text() == "", "还没有任何事件时不许编一句实时文本"


def test_the_subscription_carries_the_child_view_not_the_parent_turn():
    """订阅口拿到的是**这个 child 的视图**：身份只能从它里面来。"""
    live = _LiveFactory()
    view = _view_with_identity()
    _host, _panel, row = _panel_row(child_reader_view=view, child_live=live)

    _expand_and_wait(row)

    assert live.views and live.views[0] is view


# ============================================================ 收起 / 销毁退订
def test_collapsing_the_row_unsubscribes():
    live = _LiveFactory()
    _host, _panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    _expand_and_wait(row)
    assert live.unsubscribed == 0

    row.toggle()                                    # 收起

    assert live.unsubscribed == 1, "收起之后订阅还在：那是常驻订阅"
    assert row.live_text() == "", "收起之后实时那一句必须清掉（不许留屏幕上的旧话）"


def test_releasing_the_panel_unsubscribes_every_row():
    """整块被摘掉时（lane 的 `_drop_task_tree`）每一行的订阅都要退掉。

    为什么不是靠控件 `destroyed`：PySide 在接收者自己就是被销毁对象时会先断开它自己的
    槽，那条路不可靠。所以判据钉在"摘块的调用方显式退订"这一条上。
    """
    live = _LiveFactory()
    _host, panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    _expand_and_wait(row)
    assert live.unsubscribed == 0

    panel.release_live()

    assert live.unsubscribed == 1, "整块摘掉了订阅还留着"
    assert row.live_text() == ""


def test_a_row_removed_by_the_panel_unsubscribes():
    """`show_rows` 把某一行摘掉时，它的订阅在这里退。"""
    live = _LiveFactory()
    _host, panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    _expand_and_wait(row)
    panel.show_rows(())                     # 这一批里没有它了 → 被摘掉

    assert live.unsubscribed == 1, "被摘掉的那一行订阅还在"


# ============================================================ 实时文本上屏
def test_live_text_reaches_the_detail_and_clears_on_collapse():
    live = _LiveFactory()
    _host, _panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    _expand_and_wait(row)
    live.push("正在读 notes.txt")
    QApplication.processEvents()                    # 让信号把这一行重画

    assert "正在做（实时）：正在读 notes.txt" in row.detail_text(), row.detail_text()

    row.toggle()                                    # 收起
    row.toggle()                                    # 再展开（不该还显示旧的那一句）
    QApplication.processEvents()

    assert "正在读 notes.txt" not in row.detail_text(), row.detail_text()


def test_a_late_text_after_collapse_does_not_reach_the_row():
    """收起之后迟到的那一行文本不许再写进明细。"""
    live = _LiveFactory()
    _host, _panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=live)

    _expand_and_wait(row)
    row.toggle()                                    # 收起
    live.push("迟到的输出")
    QApplication.processEvents()

    assert "迟到的输出" not in row.detail_text(), row.detail_text()


# ============================================================ 老服务端：不订
def test_a_view_without_child_identity_never_subscribes():
    """没有 `childIdentity` 就不订——不拿父回合的输出冒充 child 的实时进度。"""
    live = _LiveFactory()
    _host, _panel, row = _panel_row(child_reader_view=_view_without_identity(),
                                    child_live=live)

    _expand_and_wait(row)

    assert live.views == [], "没有身份还去订了：那条订阅收到的是别人的帧"
    assert "正在做（实时）" not in row.detail_text(), row.detail_text()


def test_no_subscription_port_means_no_live_line():
    _host, _panel, row = _panel_row(child_reader_view=_view_with_identity(), child_live=None)

    _expand_and_wait(row)

    assert "正在做（实时）" not in row.detail_text(), row.detail_text()


# ============================================================ 一句摘要的取法
def test_live_line_takes_the_last_line_and_truncates():
    from pet.assistant.harness_lane import LIVE_TEXT_LIMIT, live_line

    display = types.SimpleNamespace(text="第一行\n\n  第三行 另外一些字  ", payload={})
    assert live_line(display) == "第三行 另外一些字"

    durable = types.SimpleNamespace(text="", payload={"summary": "读完了 notes.txt"})
    assert live_line(durable) == "读完了 notes.txt"

    long_line = types.SimpleNamespace(text="甲" * (LIVE_TEXT_LIMIT + 50), payload={})
    assert len(live_line(long_line)) == LIVE_TEXT_LIMIT

    assert live_line(types.SimpleNamespace(text="", payload={})) == ""


# ============================================================ lane 那一段接线
class _FakeClient:
    def __init__(self) -> None:
        self.profile_id = "profile:local"
        self.backend_id = "backend:local-harness"
        self.attached: list = []
        self.callbacks: list = []
        self.detached: list = []

    def attach(self, identity, **kwargs):
        self.attached.append((identity, kwargs))
        return types.SimpleNamespace(subscription_id="sub:child")

    def subscribe(self, callback):
        self.callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self.callbacks:
                self.callbacks.remove(callback)

        return unsubscribe

    def detach(self, subscription_id, *, reason="idle"):
        self.detached.append((subscription_id, reason))
        return {}


def _lane_with(client):
    from pet.assistant import harness_lane as lane_mod

    _qapp()
    body = QWidget()
    from PySide6.QtWidgets import QLabel, QVBoxLayout

    from pet.assistant.activity_dock import ActivityDock

    layout = QVBoxLayout(body)
    layout.addWidget(QLabel("tail", body))
    panel = types.SimpleNamespace(
        conversation_body=body, conversation_layout=layout, activity_dock=ActivityDock(),
        config={},
        _current_session_id=lambda: "sess-live",
        _sync_empty_state=lambda: None,
        _set_state=lambda *args, **kwargs: None)
    lane = lane_mod.HarnessLane(panel)
    assistant = types.SimpleNamespace(_client=client, client=lambda: client)
    lane._assistant = assistant
    lane.assistant = lambda: assistant
    return lane


def test_the_lane_attaches_with_the_child_identity_and_detaches_on_teardown():
    client = _FakeClient()
    lane = _lane_with(client)
    received: list = []

    teardown = lane._subscribe_child_live(_view_with_identity(), received.append)

    assert teardown is not None
    assert wait_for_qt(lambda: bool(client.attached), budget=5), "attach 没有真正发起"
    identity, kwargs = client.attached[0]
    assert identity.session_id == "session:child", identity
    assert identity.branch_id == "branch:child", identity
    assert kwargs.get("want_display") is True, kwargs
    assert wait_for_qt(lambda: bool(client.callbacks), budget=5), "没有 subscribe 就收不到任何事件"
    teardown()
    assert client.callbacks == [], "退订之后回调还在"
    assert wait_for_qt(lambda: bool(client.detached), budget=5), "detach 没有真正发起"
    assert client.detached == [("sub:child", "idle")], client.detached


def test_the_lane_forwards_display_and_durable_text_to_the_row():
    client = _FakeClient()
    lane = _lane_with(client)
    received: list = []
    identity = types.SimpleNamespace(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:child", branch_id="branch:child")

    lane._subscribe_child_live(_view_with_identity(), received.append)
    assert wait_for_qt(lambda: bool(client.callbacks), budget=5), "订阅回调没有建立"
    callback = client.callbacks[0]
    callback(types.SimpleNamespace(identity=identity, text="在想下一步", payload={}))
    callback(types.SimpleNamespace(
        identity=identity, text="", payload={"summary": "调用了 fs.read"}))

    assert received == ["在想下一步", "调用了 fs.read"], received


def test_the_lane_will_not_subscribe_without_an_identity():
    client = _FakeClient()
    lane = _lane_with(client)

    assert lane._subscribe_child_live(_view_without_identity(), lambda _text: None) is None
    assert client.attached == []
