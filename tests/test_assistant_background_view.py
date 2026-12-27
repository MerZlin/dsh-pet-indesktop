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


def _lane(client):
    from pet.assistant import harness_lane as lane_mod
    from pet.harness_client import SessionIdentity

    _qapp()
    from pet.assistant.activity_dock import ActivityDock

    body = QWidget()
    layout = QVBoxLayout(body)
    layout.addWidget(QLabel("tail", body))
    states: list = []
    # 后台服务一栏挂在**输入栏上方的活动坞**里（`background` 槽），不是消息流；
    # `conversation_layout` 只留作"没有被撑开"的反面对照。
    panel = types.SimpleNamespace(
        conversation_body=body,
        conversation_layout=layout,
        activity_dock=ActivityDock(),
        config={},
        _current_session_id=lambda: "sess-bg",
        _sync_empty_state=lambda: None,
        _set_state=lambda text, **kwargs: states.append((text, kwargs)),
        states=states,
    )
    lane = lane_mod.HarnessLane(panel)
    identity = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:x", branch_id="branch:main")
    lane.assistant = lambda: types.SimpleNamespace(
        client=lambda: client, identity=lambda session_id: identity)
    lane.harness_session_id = lambda: "sess-bg"
    return lane, panel


# ============================================================ 有服务才出现
def test_no_services_means_no_block_at_all():
    client = _FakeClient(services=())
    lane, panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: client.list_calls > 0)
    _pump(lambda: False, timeout=0.1)          # 让回音落地

    assert lane._background_panel is None, "一个服务都没有却画出了空壳"
    assert panel.conversation_layout.count() == 1
    assert panel.activity_dock.layout().count() == 0
    assert panel.activity_dock.isHidden(), "没有服务时坞里连空槽都不留"


def test_a_running_service_is_listed_with_command_state_and_age():
    client = _FakeClient(services=[_service_wire()])
    lane, panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    block = lane._background_panel
    assert block.parent() is panel.activity_dock, "后台服务是运行事实，挂在输入栏上方的坞里"
    assert panel.activity_dock.layout().indexOf(block) >= 0
    assert not block.isHidden() and not panel.activity_dock.isHidden()
    assert not panel.conversation_body.isAncestorOf(block)
    assert panel.conversation_layout.count() == 1, "消息流没有被后台服务一栏撑开"
    row = lane._background_panel.row_widgets()[0]

    text = row.text_label.text()
    assert text == "python -m http.server", text
    assert row.glyph_state() == "running", row.glyph_state()
    assert row.state_text() == "进行中", row.state_text()
    assert row.lifetime_label.text() == "65 秒"
    assert "本轮" not in text and "pid 4242" not in text, text
    row.expand_button.click()
    assert row.glyph_state() == "running"
    assert "正在运行" not in row.detail_text()
    assert "pid 4242" in row.detail_text()


def test_the_retain_button_only_appears_for_a_turn_owned_running_service():
    turn_owned = _FakeClient(services=[_service_wire()])
    lane, _panel = _lane(turn_owned)
    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    assert not row.retain_button.isVisibleTo(row)
    row.expand_button.click()
    assert row.retain_button.isVisibleTo(row)

    retained = _FakeClient(services=[_service_wire(ownerScope="session", revision=4)])
    lane2, _panel2 = _lane(retained)
    lane2.refresh_background_services()
    assert _pump(lambda: lane2._background_panel is not None)
    row = lane2._background_panel.row_widgets()[0]
    row.expand_button.click()
    assert not row.retain_button.isVisibleTo(row), "已经保留过的服务还在显示「保留运行」"
    assert "已保留" in row.expand_button.accessibleDescription()


# ============================================================ 动作
def test_retain_carries_the_revision_the_row_read_and_then_refreshes():
    client = _FakeClient(services=[_service_wire(revision=7)])
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.request_retain()

    assert _pump(lambda: bool(client.retain_calls))
    assert client.retain_calls == [("bg-1", 7)], client.retain_calls
    # 成功之后要重读一次列表（不靠本地猜状态）
    assert _pump(lambda: client.list_calls >= 2), client.list_calls


def test_a_refused_retain_says_it_did_not_happen():
    client = _FakeClient(services=[_service_wire(revision=2)],
                         action_error=RuntimeError("revision_conflict"))
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.request_retain()

    assert _pump(lambda: "没做成" in row.note_text()), row.note_text()
    assert "revision_conflict" in row.note_text(), row.note_text()
    assert row.note_label.property("failed") is True


def test_stop_acts_on_one_service_and_reports_success():
    client = _FakeClient(services=[_service_wire(revision=3)])
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.stop_button.click()
    assert client.stop_calls == []
    assert row.stop_button.text() == "确认停止"
    row.stop_button.click()

    assert _pump(lambda: bool(client.stop_calls))
    assert client.stop_calls == [("bg-1", 3)]
    assert _pump(lambda: "已停止" in row.note_text()), row.note_text()


def test_a_duplicate_action_is_not_dressed_up_as_a_second_act():
    client = _FakeClient(services=[_service_wire(revision=1)], duplicate=True)
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.request_retain()

    assert _pump(lambda: "已经保留过" in row.note_text()), row.note_text()


# ============================================================ 日志与未知
def test_a_read_failure_does_not_draw_an_empty_block():
    client = _FakeClient(services=[], error=RuntimeError("link down"))
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: client.list_calls > 0)
    _pump(lambda: False, timeout=0.1)

    assert lane._background_panel is None
    assert lane._background_busy is False, "读失败之后还挂在「在飞」状态，连一次都读不回来了"


def test_first_failed_refresh_reports_unknown_instead_of_an_empty_list(tmp_path):
    panel = _real_panel(tmp_path)
    client = _FakeClient(error=ConnectionError("background.list disconnected"))
    lane, _ = _wire(panel, client)
    try:
        panel.show()
        assert _pump(lambda: client.list_calls > 0 and not lane._background_busy)
        assert lane._background_panel is None
        assert panel.attachment_notice.isVisible()
        assert "后台服务状态未更新" in panel.attachment_notice_text()
        client.error = None
        assert lane.refresh_background_services()
        assert _pump(lambda: not lane._background_busy)
        assert "后台服务状态未更新" not in panel.attachment_notice_text()
    finally:
        panel.close()


def test_failed_refresh_marks_previous_rows_stale_until_the_next_success():
    client = _FakeClient(services=[_service_wire()])
    lane, panel = _lane(client)
    panel.activity_dock.show()
    try:
        assert lane.refresh_background_services()
        assert _pump(lambda: lane._background_panel is not None)
        block = lane._background_panel
        row, = block.row_widgets()
        block.header.click()  # 即使折叠旧行，也能看见刷新失败。
        client.error = ConnectionError("background.list disconnected")
        assert lane.refresh_background_services()
        assert _pump(lambda: not lane._background_busy)
        assert block.header.title_label.isVisible()
        assert "状态未更新" in block.header_title()
        block.header.click()
        assert "状态未更新" in block.header_title()
        assert block.row_widgets() == (row,)

        client.error = None
        assert lane.refresh_background_services()
        assert _pump(lambda: not lane._background_busy)
        assert "状态未更新" not in block.header_title()
        assert "1 个在跑" in block.header_meta()
    finally:
        panel.activity_dock.close()


def test_unknown_child_count_leaves_only_pid_in_the_footer():
    client = _FakeClient(services=[_service_wire(activeProcesses=None)])
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.toggle()

    assert row.detail_text().splitlines() == ["serving", "pid 4242"]


def test_missing_log_chunks_are_named_not_glossed_over():
    stdout = dict(_service_wire()["stdout"])
    stdout["missingChunks"] = 2
    stdout["chunks"] = [{"sequence": 0}, {"sequence": 1}, {"sequence": 2}]
    client = _FakeClient(services=[_service_wire(stdout=stdout)])
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.toggle()

    detail = row.detail_text()
    assert "缺 2 块" in detail, detail
    assert "不当作完整日志" in detail, detail


def test_a_keep_alive_request_is_shown_as_a_request_not_a_grant():
    client = _FakeClient(services=[_service_wire(
        keepAlive={"requested": True, "granted": False, "grantSource": "none"})])
    lane, _panel = _lane(client)

    lane.refresh_background_services()
    assert _pump(lambda: lane._background_panel is not None)
    row = lane._background_panel.row_widgets()[0]
    row.toggle()

    tip = row.retain_button.toolTip()
    assert "模型请求保留，只有你能决定" in tip, tip
    assert row.retain_button.isVisibleTo(row), "模型请求过保留，用户却点不到保留"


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


def _real_panel(tmp_path):
    """真 `AssistantPanel` + 真接线层（只有传输被换成假 client，链路一行不替换）。"""
    from pet.assistant import panel as asst_panel
    from pet.config import Config

    from tests.test_assistant_panel import _FakeService

    base = tmp_path / "config-root"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=base)
    config.set("assistant_harness_engine", "stdio")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    return asst_panel.AssistantPanel(config, service=_FakeService())


def _wire(panel, client):
    """把真接线接到假 client 上，并数一数 `refresh_background_services` 被叫了几次。"""
    from pet.assistant import harness_lane as lane_mod
    from pet.harness_client import SessionIdentity

    from tests.test_harness_projection import IDENTITY

    lane = lane_mod.lane_for(panel)
    assert lane is not None, "引擎开着却没有 Harness 接线"
    identity = SessionIdentity(
        profile_id="profile:local", backend_id="backend:local-harness",
        session_id="session:x", branch_id="branch:main")
    lane._assistant = types.SimpleNamespace(
        client=lambda: client, identity=lambda session_id: identity,
        close=lambda: None)
    # 这一窗的**规范会话 token**：必须与 `_view_with_exec_start` 造出来的帧逐字相同
    # （那一批帧的身份来自 `tests.test_harness_projection.IDENTITY`）。真实投影一定带
    # 会话身份，迟到帧守卫拿它与 lane 的 `harness_session_id()` 逐维比——两边不一致时
    # 帧被**正确地**丢掉，用例却会把它读成"这一帧没触发刷新"。
    lane.harness_session_id = lambda: IDENTITY["sessionId"]
    calls: list = []
    real = lane.refresh_background_services

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    lane.refresh_background_services = counted
    return lane, calls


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


def _drop(panel) -> None:
    from pet.assistant import harness_lane as lane_mod

    from tests.test_assistant_panel import _pump_deferred

    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def test_a_frame_carrying_a_successful_exec_start_puts_the_row_on_the_page(tmp_path):
    """回合进行中一帧到达 → 读**一次**、那一栏出现、「保留运行」能点。"""
    client = _FakeClient(services=[_service_wire()])
    panel = _real_panel(tmp_path)
    try:
        lane, calls = _wire(panel, client)
        calls.clear()

        lane.on_view(_view_with_exec_start())

        assert calls, "回合进行中那一帧没有触发刷新：这一栏在回合结束前永远上不了屏"
        assert _pump(lambda: lane._background_panel is not None), (
            "回合进行中起的后台服务没有那一栏")
        row = lane._background_panel.row_widgets()[0]
        assert row.task_id() == "bg-1", row.task_id()
        row.expand_button.click()
        assert row.retain_button.isVisibleTo(row), "「保留运行」必须能点"
        assert row.retain_button.text() == "保留运行", row.retain_button.text()
        assert len(calls) == 1, f"一帧只该换一次列表读取：读了 {len(calls)} 次"
        assert client.list_calls == 1, client.list_calls
    finally:
        _drop(panel)


def test_the_same_exec_start_row_repeated_in_later_frames_reads_only_once(tmp_path):
    """同一个工具行在后续每一帧里都会重投：按**事件**去重，不按帧数计费。"""
    client = _FakeClient(services=[_service_wire()])
    panel = _real_panel(tmp_path)
    try:
        lane, calls = _wire(panel, client)
        calls.clear()
        view = _view_with_exec_start()
        for _ in range(5):
            lane.on_view(view)

        assert _pump(lambda: client.list_calls >= 1), client.list_calls
        _pump(lambda: False, timeout=0.2)
        assert len(calls) == 1, f"同一个 exec.start 重投 5 帧，却读了 {len(calls)} 次"
        assert client.list_calls == 1, client.list_calls
    finally:
        _drop(panel)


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


def test_the_row_never_polls_there_is_no_timer_behind_it(tmp_path):
    """没有事件的 200 ms 里不读列表；允许一次性延后提示，禁止重复定时器刷新。

    `singleShot` 只把页内提示挪到下一拍，避免它被会话加载清掉，不会周期性拉取列表。
    """
    from pet.assistant import harness_lane as lane_mod

    client = _FakeClient(services=[_service_wire()])
    panel = _real_panel(tmp_path)
    try:
        lane, calls = _wire(panel, client)
        calls.clear()
        lane.on_view(_view_with_exec_start())
        assert _pump(lambda: lane._background_panel is not None)
        reads = client.list_calls
        calls.clear()

        _pump(lambda: False, timeout=0.2)      # 什么都不发生

        assert client.list_calls == reads, (
            f"没有事件，却多读了 {client.list_calls - reads} 次列表：这就是轮询")
        assert not calls, "没有事件却调了刷新"
        for name in ("harness_lane.py", "background_view.py"):
            source = (Path(lane_mod.__file__).parent / name).read_text(encoding="utf-8")
            _assert_no_repeating_timers(source, name)
    finally:
        _drop(panel)


def test_returning_to_the_conversation_page_reads_once_on_both_branches(tmp_path):
    """`back_to_conversation` 的两个分支（restore=True / False）都要读一次。"""
    from pet.assistant import panel as asst_panel

    client = _FakeClient(services=[_service_wire()])
    panel = _real_panel(tmp_path)
    try:
        lane, calls = _wire(panel, client)
        for restore in (True, False):
            panel.open_settings()
            assert panel.current_page() == asst_panel.PAGE_SETTINGS, panel.current_page()
            calls.clear()
            panel.back_to_conversation(restore=restore)
            assert len(calls) == 1, (
                f"restore={restore}：回到对话页没有读一次后台服务（读了 {len(calls)} 次）")
            assert _pump(lambda: lane._background_panel is not None), (
                f"restore={restore}：回到对话页之后那一栏没有出现")
            row = lane._background_panel.row_widgets()[0]
            if not row.is_expanded():
                row.expand_button.click()
            assert row.retain_button.isVisibleTo(row)
    finally:
        _drop(panel)


def test_reopening_the_assistant_window_reads_the_list_once(tmp_path):
    """打开助手窗也是"打开助手页"：回合中藏着窗重开时，这一栏要按真值上屏（读一次）。"""
    client = _FakeClient(services=[_service_wire()])
    panel = _real_panel(tmp_path)
    try:
        lane, calls = _wire(panel, client)
        calls.clear()
        panel.show()
        assert calls == [1], "窗口显示时没有读一次（回合中藏着窗重开时看不到那一栏）"
        assert _pump(lambda: lane._background_panel is not None)
        row = lane._background_panel.row_widgets()[0]
        if not row.is_expanded():
            row.expand_button.click()
        assert row.retain_button.isVisibleTo(row)
    finally:
        _drop(panel)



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
