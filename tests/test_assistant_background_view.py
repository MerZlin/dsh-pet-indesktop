# -*- coding: utf-8 -*-
"""页内「后台服务」一栏（L1 产品侧）：有服务才出现、保留得住、停得掉、失败要说。

这一批钉的是**用户能摸到的那一层**：

* 没有服务时整块不存在（不留空壳）；
* 折叠行可看出状态；子进程事实仅在明细，无已知计数时只写 pid；
* 「保留运行」只在还是本轮、且仍在跑时出现；点它带**读到的 revision**；
* 服务端拒绝（旧 revision / 不是我的）时，行上写"没做成"并标失败，**不假装保留成功**；
* 成功之后重读一次列表（不轮询、也不靠本地猜）；
* 日志缺块时明说缺，不把预览当完整日志。
"""

from __future__ import annotations

import ast
import os
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget  # noqa: E402

_APP: list = []


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


def _pump(predicate, *, timeout: float = 10.0) -> bool:
    app = QApplication.instance() or _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _service_wire(**overrides) -> dict:
    payload = {
        "taskId": "bg-1",
        "state": "running",
        "stopReason": "",
        "ownerScope": "turn",
        "ownerSessionId": "session:x",
        "revision": 1,
        "turnId": "turn:t1",
        "ownedByThisTurn": True,
        "keepAlive": {"requested": False, "granted": False, "grantSource": "none"},
        "pid": 4242,
        "program": "python",
        "args": ["-m", "http.server"],
        "cwd": "C:/work",
        "ageMs": 65_000,
        "lifetimeEnforced": True,
        "cancelArmed": True,
        "activeProcesses": 1,
        "stdout": {"text": "serving\n", "keptBytes": 8, "omittedBytes": 0,
                   "complete": False, "blobRef": None, "blobError": "",
                   "logBytes": 8, "chunkBytes": 65_536, "missingChunks": 0, "chunks": []},
        "stderr": {"text": "", "keptBytes": 0, "omittedBytes": 0, "complete": True,
                   "blobRef": None, "blobError": "", "logBytes": 0,
                   "chunkBytes": 65_536, "missingChunks": 0, "chunks": []},
    }
    payload.update(overrides)
    return payload


def _list_wire(*services, quiescent: bool = False) -> dict:
    return {
        "kind": "backgroundList",
        "ownerSessionId": "session:x",
        "processes": list(services),
        "runningCount": sum(1 for item in services if item.get("state") == "running"),
        "quiescent": quiescent,
        "captureLimitBytes": 1_048_576,
        "maxProcesses": 4,
    }


class _FakeClient:
    """只实现这条链用到的那四个方法（其余一律不许被顺手动到）。"""

    def __init__(self, *, services=(), error=None, action_error=None, duplicate=False) -> None:
        self.profile_id = "profile:local"
        self.backend_id = "backend:local-harness"
        self._services = list(services)
        self.error = error
        self.action_error = action_error
        self.duplicate = duplicate
        self.list_calls = 0
        self.retain_calls: list = []
        self.stop_calls: list = []

    def background_list(self, identity, **_kwargs):
        from pet.harness_client.client import BackgroundList

        self.list_calls += 1
        if self.error is not None:
            raise self.error
        return BackgroundList.from_wire(_list_wire(*self._services))

    def background_retain(self, identity, task_id, *, expected_revision=None, **_kwargs):
        from pet.harness_client.client import BackgroundControl

        self.retain_calls.append((str(task_id), expected_revision))
        if self.action_error is not None:
            raise self.action_error
        return BackgroundControl.from_wire({
            "kind": "backgroundRetain", "taskId": task_id, "ownerScope": "session",
            "ownerSessionId": "session:x", "revision": int(expected_revision or 1) + 1,
            "state": "running", "duplicate": self.duplicate, "deadlineScope": "session_end",
        })

    def background_stop(self, identity, task_id, *, expected_revision=None, **_kwargs):
        from pet.harness_client.client import BackgroundControl

        self.stop_calls.append((str(task_id), expected_revision))
        if self.action_error is not None:
            raise self.action_error
        return BackgroundControl.from_wire({
            "kind": "backgroundStop", "taskId": task_id, "ownerScope": "session",
            "ownerSessionId": "session:x", "revision": int(expected_revision or 1) + 1,
            "state": "stopped", "duplicate": self.duplicate, "deadlineScope": "session_end",
        })


@pytest.fixture
def background_card():
    from pet.assistant import theme
    from pet.assistant.background_view import BackgroundServicesPanel
    from pet.harness_client.client import BackgroundService

    app = _qapp()
    card = BackgroundServicesPanel()
    card.setStyleSheet(theme.stylesheet({}))

    def show(**overrides):
        card.show_services([BackgroundService.from_wire(_service_wire(**overrides))])
        card.resize(760, card.sizeHint().height())
        card.show()
        row = card.row_widgets()[0]
        if not row.is_expanded():
            row.expand_button.click()
        app.processEvents()
        return card, row

    yield show
    card.close()


def _visible_background_text(card):
    from PySide6.QtWidgets import QAbstractButton, QPlainTextEdit

    labels = card.findChildren(QLabel) + card.findChildren(QAbstractButton)
    return "\n".join([label.text() for label in labels if label.isVisible() and label.text()] + [
        log.toPlainText() for log in card.findChildren(QPlainTextEdit) if log.isVisible()
    ])


def test_expanded_background_service_has_only_one_visible_command(background_card):
    card, row = background_card()
    text = _visible_background_text(card)
    assert "命令" not in text and "状态" not in text, text
    assert row.text_label.isVisible() and row.text_label.text() == "python -m http.server"
    assert text.count("python -m http.server") == 1, text
    # 明细那一层软底里的顺序：日志在上、pid 事实在下、「保留运行」在最右下一格
    assert sorted(_visible_background_text(row.log.parentWidget()).splitlines()) == sorted([
        "pid 4242 · 还有 1 个子进程", "保留运行", "serving",
    ])
    assert row.log.geometry().top() < row.detail_label.geometry().top()
    row.expand_button.click()
    assert _visible_background_text(card).count("python -m http.server") == 1


def test_background_output_shows_only_nonempty_content_and_no_lifetime_label(background_card):
    card, row = background_card()
    text = _visible_background_text(card)
    assert row.log.toPlainText().splitlines() == ["serving"]
    assert row.detail_label.font().pixelSize() == 13
    assert row.detail_label.geometry().top() > row.log.geometry().bottom()
    for term in ("预览保留", "字节", "进程树", "开头部分已保留", "还没有输出",
                 "到期会停止", "标准输出", "错误输出"):
        assert term not in text, (term, text)
    row.expand_button.click()
    assert "到期会停止" not in _visible_background_text(card)


def test_background_truncation_retains_both_byte_counts(background_card):
    stdout = dict(_service_wire()["stdout"], omittedBytes=512)
    _card, row = background_card(stdout=stdout)
    detail = row.detail_text()
    assert "日志不全：已显示 8 字节，另有 512 字节未保留" in detail


def test_background_uses_only_a_detail_rule_and_aligns_actions(background_card):
    from PySide6.QtGui import QColor

    card, row = background_card()
    card.resize(760, card.sizeHint().height())
    _qapp().processEvents()
    detail = row.log.parentWidget()
    image = detail.grab().toImage()
    assert image.pixelColor(0, image.height() // 2) != QColor("#E3E6EA")
    assert image.pixelColor(image.width() - 1, image.height() // 2) != QColor("#E3E6EA")
    assert all(button.isVisible() for button in (row.retain_button, row.stop_button, row.expand_button))
    assert abs(row.stop_button.geometry().center().y() - row.expand_button.geometry().center().y()) <= 1
    assert row._detail.isAncestorOf(row.retain_button)
    assert row.retain_button.mapTo(row, row.retain_button.rect().topLeft()).y() >= 24
    assert row.stop_button.geometry().right() == row.contentsRect().right()


# ============================================================ 回合进行中就要有这一栏
# 真缺陷（L1）：刷新原来只在「回合结束 / 翻开助手页 / 点完动作」三处调，而内核
# `ExecStart::on_turn_end` 会先把 turn-owned 的进程停掉——用户只能在回合结束**之前**
# 点「保留运行」，而那时这一栏根本还没上屏。下面这几条钉的就是"回合进行中那一帧到达
# 就要有它"，同时钉住零轮询（不许用定时器把它变成轮询）。


def _view_with_exec_start(*, turn_id="turn:t1", operation_id="op:start"):
    """一帧**真投影**视图：`exec.start` 已经成功（后台服务就是那一刻起来的）。"""
    from pet.assistant import harness_projection as projection_mod
    from pet.harness_client import projection as canonical

    from tests.test_harness_projection import durable, tool_call, tool_result, transition

    harness = projection_mod.HarnessProjection(
        canonical.SessionProjection(), turn_id=turn_id)
    for message in (
        durable("user_intent", {"submissionId": "submission:s1"}, 1),
        tool_call(2, operation_id, name="exec.start", effect="exec",
                  target="python -m http.server"),
        transition(3, operation_id, "started"),
        tool_result(4, operation_id, "succeeded", summary="started bg-1"),
    ):
        harness.apply(message)
    view = harness.snapshot()
    assert [(row.tool_name, row.operation_id) for row in view.tools] == [
        ("exec.start", operation_id)], view.tools
    return view


def _assert_no_repeating_timers(source: str, filename: str) -> None:
    tree = ast.parse(source, filename=filename)
    timer_types = {"QTimer", "QBasicTimer", "Timer"}
    timer_aliases = {
        alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for alias in node.names if alias.name in timer_types and alias.asname
    }
    forbidden = timer_types | timer_aliases | {"setInterval", "startTimer"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            continue
        assert name not in forbidden, (
            f"{filename}:{node.lineno} 调用了 {name}：这一栏不许用重复定时器刷新")


@pytest.mark.parametrize(("source", "marker"), [
    ("timer = QTimer(panel)\ntimer.timeout.connect(refresh)\ntimer.start(1000)", "QTimer"),
    ("from PySide6.QtCore import QTimer as Clock\nClock(panel).start(1000)", "Clock"),
    ("timer.setInterval(1000)\ntimer.start()", "setInterval"),
    ("panel.startTimer(1000)", "startTimer"),
])
def test_the_source_guard_rejects_repeating_timers(source, marker):
    with pytest.raises(AssertionError, match=rf"background_view\.py:\d+ 调用了 {marker}："):
        _assert_no_repeating_timers(source, "background_view.py")


def test_background_disclosure_is_one_line_and_hides_pid_and_logs():
    from pet.assistant import theme
    from pet.assistant.background_view import BackgroundServicesPanel
    from pet.harness_client.client import BackgroundService

    app = _qapp()
    host = QWidget()
    layout = QVBoxLayout(host)
    card = BackgroundServicesPanel(host)
    layout.addWidget(card)
    layout.addStretch(1)
    host.setStyleSheet(theme.stylesheet({}))
    card.show_services([BackgroundService.from_wire(_service_wire())])
    host.resize(400, 400)
    host.show()
    try:
        app.processEvents()
        row, = card.row_widgets()
        # 一张卡 = 标题行 + 一行服务（+ 两者之间的 8px 节奏），不再是"一整块 24px 的行"
        expected = theme.ACTION_ROW_HEIGHT * 2 + theme.ACTIVITY_GAP
        assert card.geometry().height() == expected, (card.geometry(), card.devicePixelRatioF())
        assert card.header.height() == row.expand_button.height() == theme.ACTION_ROW_HEIGHT
        assert not row.is_expanded()
        collapsed = _visible_background_text(card)
        print(f"background: collapsed height={card.height()}px")
        assert collapsed.splitlines() == [
            "后台服务", "1 个 · 1 个在跑", "python -m http.server", "进行中", "65 秒", "停止",
        ]
        assert row.stop_button.isVisible() and not row.retain_button.isVisible()
        row.expand_button.click()
        app.processEvents()
        expanded = _visible_background_text(card)
        print(f"background: expanded height={card.height()}px")
        assert "pid 4242 · 还有 1 个子进程" in expanded and "serving" in expanded
        assert row.retain_button.isVisible()
        for text in (collapsed, expanded):
            # "正在运行" 不在禁列里：新口径要求行右侧把运行状态说出来（图形之外再给一个词）。
            for term in ("本轮", "到期会停止", "预览保留", "进程树", "标准输出", "错误输出",
                         "开头部分已保留", "还没有输出", "1 个服务 · 1 个在跑", "命令", "状态"):
                assert term not in text, (term, text)
    finally:
        host.close()


def test_no_pid_hides_the_entire_footer_even_with_a_known_child_count(background_card):
    card, row = background_card(pid=None)
    assert not row.detail_label.isVisible()
    assert "子进程" not in _visible_background_text(card)


@pytest.mark.parametrize(("reason", "copy"), [("turn_end", "本轮已结束"), ("new_reason", "停止原因未知")])
def test_background_diagnostics_stay_in_tooltips(background_card, reason, copy):
    wire = _service_wire()
    _, row = background_card(
        state="stopped", stopReason=reason, exitCode=7,
        stdout=dict(wire["stdout"], blobError="write_failed"),
        stderr=dict(wire["stderr"], blobError="disk_full"),
    )
    text = row.detail_text()
    assert copy in text and copy in row.expand_button.accessibleDescription()
    assert "serving" in text and "退出码 7" in text and "日志未能保存" in text
    assert reason in row.expand_button.toolTip()
    for error in ("write_failed", "disk_full"):
        assert error in row.log.toolTip()
    for code in (reason, "write_failed", "disk_full"):
        assert code not in text + row.expand_button.accessibleDescription()


def test_expanded_background_log_is_bounded_but_keeps_earlier_lines(background_card):
    lines = [f"line {i}" for i in range(16)]
    stdout = dict(_service_wire()["stdout"], text="\n".join(lines))
    _, row = background_card(stdout=stdout, activeProcesses=0)
    assert row.log.isVisible()
    assert row.log.height() <= 200
    assert row.log.toPlainText().splitlines() == lines
    assert row.log.verticalScrollBar().maximum() > 0


def test_expired_stop_confirmation_cannot_send_a_request(monkeypatch):
    from pet.assistant import background_view
    from pet.harness_client.client import BackgroundService

    _qapp()
    row = background_view.BackgroundServiceRow(BackgroundService.from_wire(_service_wire()))
    calls = []
    now = 1.0
    monkeypatch.setattr(background_view.time, "monotonic", lambda: now)
    row.stopRequested.connect(lambda *args: calls.append(args))
    row.stop_button.click()
    now += 3
    row.stop_button.click()
    assert calls == []
    row.stop_button.click()
    assert calls == [("bg-1", 1)]


def test_the_bridge_hands_the_worker_a_port_not_itself(monkeypatch):
    """`background.*` 的结局由模块级函数投回：worker 帧里没有投递桥（→ 面板）。

    改前的形状是 `run_action(callable_, lambda result, error: self.refreshed.emit(...))`：
    那个 lambda 捕获 `self`（`BackgroundBridge`，QObject）。同一族里它比"握面板"轻一档，
    但仍是"worker 持有 QObject、由它决定最后一次释放发生在哪根线程"。
    """
    from functools import partial

    from pet.assistant import background_view

    _qapp()
    captured: list = []
    monkeypatch.setattr(
        background_view, "run_action", lambda call, on_result: captured.append(on_result))
    bridge = background_view.BackgroundBridge()
    try:
        bridge.request_refresh(lambda: None)
        bridge.request_action("stop", "bg-1", lambda: None)
        assert len(captured) == 2, captured
        for on_result in captured:
            assert isinstance(on_result, partial), on_result
            assert on_result.func is background_view._post_outcome, on_result.func
            assert not any(isinstance(arg, background_view.BackgroundBridge)
                           for arg in on_result.args), on_result.args

        refreshed, acted = [], []
        bridge.refreshed.connect(lambda result, error: refreshed.append((result, error)))
        bridge.acted.connect(
            lambda action, task_id, result, error: acted.append((action, task_id, result, error)))
        captured[0]("列表", "")
        captured[1]("停止回执", "")
        assert refreshed == [("列表", "")], refreshed
        assert acted == [("stop", "bg-1", "停止回执", "")], acted
    finally:
        bridge.deleteLater()
