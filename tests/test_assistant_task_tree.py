# -*- coding: utf-8 -*-
"""产品侧子任务树（4.5 无遗漏台账 D1，2026-11-18）。

现场：`grep "task.spawn|childSession|子任务" pet/assistant/*.py` = 0 命中——Rust 侧八个
文件都齐了（`task.spawn/list/read/cancel` + fold/merge/budget），产品侧**一个 child 都看不见**：
不能看状态、不能看额度、不能看产物、不能取消，child 的审批要等父回合的卡顺带撞上。

四条判据：

1. **父子关系只从 durable 事实折**（`pet/assistant/task_tree.py`，零 Qt）：`task.spawn`
   的成功/被拒、`task.read` 的状态词、`task.cancel` 的"请求过"、父回合的终态。
   一行读不懂就如实标"读不懂"，不悄悄少一个 child。
2. **父回合结束之后不再有假忙**：父已终态、child 从没回报过 ⇒ 那一行是"未回报"，
   不是"进行中"。
3. **页内一块，不是弹窗**：`SubtaskPanel` 插在消息流里（`parent()` 是会话容器），
   一个 child 都没有时根本不存在。
4. **取消照实说**：子任务没有单独停止通道，按钮的提示与按下后那一行都写"停止本回合，
   子任务一并收口"，绝不画成"只停了这一个"。

摘要格式是两侧共用的契约：Rust 侧
`crates/pet-tools/tests/h0_w68_spawn_limits.rs::the_answer_lines_are_the_shape_the_product_folds`
钉着同一句话，改一处必须同时改另一处。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
import sys

pytest.importorskip("PySide6")

_APP: list = []
_PRODUCT_TURN_ID = "4129a7e1c8b34f6d9a0e2c7b8d1f5a63"


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return app


def _tree():
    from pet.assistant import task_tree

    return task_tree


def _row(tool, summary, *, outcome="succeeded", operation="op-1", turn="turn:t1",
         output_ref=None):
    return {
        "tool_name": tool,
        "summary": summary,
        "outcome": outcome,
        "operation_id": operation,
        "turn_id": turn,
        "output_ref": dict(output_ref or {}),
    }


def _spawn(task_id="task:7-0001", *, requests=3, wall=600_000, tool=300_000,
           operation="op-spawn"):
    return _row(
        "task.spawn",
        f"child {task_id} is spawned ({requests} request(s) reserved, {wall} ms wall clock, "
        f"{tool} ms tool time)",
        operation=operation)


# ---------------------------------------------------------------------------
# 1. 折叠：父子关系与每个 child 的事实
# ---------------------------------------------------------------------------

def test_a_spawn_row_becomes_a_child_with_its_granted_budget():
    tree = _tree()
    rows = tree.fold([_spawn()])
    assert len(rows) == 1, "一行成功的 task.spawn 就是一个 child"
    child = rows[0]
    assert child.task_id == "task:7-0001"
    assert child.is_live, "刚派出就是进行中"
    assert child.requests == 3
    assert child.wall_clock_ms == 600_000
    assert child.tool_time_ms == 300_000
    assert "3 请求" in child.budget_text
    assert "10 分" in child.budget_text, "墙钟写成人读的分钟"
    assert "5 分" in child.budget_text


def test_a_read_row_moves_the_child_to_its_reported_status():
    tree = _tree()
    rows = tree.fold([
        _spawn(),
        _row("task.read", "task task:7-0001: committed", operation="op-read"),
    ])
    child = rows[0]
    assert child.status == "committed"
    assert not child.is_live
    assert child.status_text == "已交付"
    assert child.detail_key.endswith("op-read"), "产物要读 read 的结果体，不是 spawn 的"
    assert child.operations == ("op-spawn", "op-read")


def test_a_failed_child_keeps_its_own_status_word():
    tree = _tree()
    rows = tree.fold([
        _spawn(),
        _row("task.read", "task task:7-0001: failed", operation="op-read"),
    ])
    assert rows[0].status == "failed"
    assert rows[0].status_text == "失败"


def test_a_cancel_row_means_requested_not_stopped():
    tree = _tree()
    rows = tree.fold([
        _spawn(),
        _row("task.cancel", "task task:7-0001: cancellation requested", operation="op-cancel"),
    ])
    child = rows[0]
    assert child.cancel_requested
    assert child.is_live, "请求取消不是已停止"
    assert "已请求取消" in child.line_text
    assert "还没证明停下" in child.line_text


def test_a_parent_that_ended_never_leaves_a_child_looking_busy():
    tree = _tree()
    rows = tree.fold([_spawn()], parent_terminal=True)
    child = rows[0]
    assert not child.is_live, "父回合结束了，child 不能继续显示进行中"
    assert child.is_unreported
    assert child.status_text == "未回报"
    assert "未回报" in tree.tree_line(rows, parent_terminal=True)


def test_a_refused_spawn_is_a_row_with_its_reason_not_a_silent_drop():
    tree = _tree()
    rows = tree.fold([_row("task.spawn",
                           "2 child task(s) are already running and the limit is 2; wait for "
                           "one to finish",
                           outcome="not_started", operation="op-refused")])
    assert len(rows) == 1, "被拒也要有一行：模型试过派出去这件事本身是事实"
    assert rows[0].status == "refused"
    assert rows[0].status_text == "未派出"
    assert "already running" in rows[0].refusal


def test_a_spawn_line_this_build_cannot_read_says_so_instead_of_dropping_the_child():
    tree = _tree()
    rows = tree.fold([_row("task.spawn", "child …something else… is spawned", operation="op-x")])
    assert len(rows) == 1
    assert rows[0].status == "unreadable"
    assert rows[0].note == "child …something else… is spawned"


def test_only_task_rows_are_folded_and_list_merge_are_not_guessed():
    tree = _tree()
    rows = tree.fold([
        _row("fs.read", "read 3 files"),
        _spawn(),
        _row("task.list", "1 child task(s), 1 still running"),
        _row("task.merge", "frozen child artifacts merged", operation="op-merge"),
    ])
    assert len(rows) == 1, "只有 task.spawn/read/cancel 折进树里"
    assert rows[0].task_id == "task:7-0001"


def test_a_read_for_a_child_this_stream_never_saw_still_appears():
    tree = _tree()
    rows = tree.fold([_row("task.read", "task task:9-0002: unknown", operation="op-read")])
    assert len(rows) == 1
    assert rows[0].task_id == "task:9-0002"
    assert rows[0].status == "unknown"
    assert rows[0].status_text == "结果未知"


def test_two_children_are_ordered_by_the_row_that_made_them():
    tree = _tree()
    rows = tree.fold([
        _spawn("task:7-0001", operation="op-a"),
        _spawn("task:7-0002", operation="op-b"),
        _row("task.read", "task task:7-0002: committed", operation="op-read"),
    ])
    assert [row.task_id for row in rows] == ["task:7-0001", "task:7-0002"]
    assert tree.live_count(rows) == 1
    # 按「收尾」断言：终态词与展开区共用同一个说法（`STATUS_TEXT` 的注释里写了理由），
    # 这里钉的是用户读到的那一句，换词必须同步换这里。
    assert tree.tree_line(rows) == "2 个子任务 · 1 进行中 · 1 已完成"


def test_no_children_is_an_empty_tree_and_an_empty_line():
    tree = _tree()
    assert tree.fold([_row("fs.read", "nothing")]) == ()
    assert tree.tree_line(()) == ""


# ---------------------------------------------------------------------------
# 2. 结果体：产物只在读过结果之后才说
# ---------------------------------------------------------------------------

def test_the_result_body_is_parsed_into_artifact_facts():
    tree = _tree()
    facts = tree.parse_result_body(
        '{"taskId":"task:7-0001","status":"committed","summary":"wrote two files",'
        '"requestsUsed":2,"verificationState":"child_self_reported",'
        '"artifactRefs":[{"path":"a.txt","sha256":"sha256:aa","bytes":12}],'
        '"changedPaths":[{"path":"a.txt","kind":"added"}]}')
    assert facts.requests_used == 2
    assert facts.verification_state == "child_self_reported"
    assert facts.artifact_count == 1
    assert facts.artifact_lines() == ("a.txt（12 字节）",)
    assert len(facts.changed_paths) == 1
    assert facts.error == ""


def test_a_body_that_is_not_json_is_an_error_and_not_an_empty_artifact_list():
    tree = _tree()
    facts = tree.parse_result_body("not json at all")
    assert facts.error, "读不懂要说读不懂"
    assert facts.artifact_lines() == ()
    assert _tree().parse_result_body("").error


# ---------------------------------------------------------------------------
# 3. 页内视图：不是弹窗，一个 child 都没有时不存在
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 4. 取消：**只停这一个** child（W69-D1 收口后的口径）
# ---------------------------------------------------------------------------

def _settle_outcome(widget, *, timeout=10.0):
    """等一行真的拿到取消结局（真的工作线程 + 真的事件循环，宽预算轮询）。"""
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if widget.cancel_outcome() is not None:
            return widget.cancel_outcome()
        time.sleep(0.01)
    raise AssertionError("这一行没有拿到取消结局")


# ---------------------------------------------------------------------------
# 5. 接线：真的挂进输入栏上方的活动坞，真的落在回合停止上
# ---------------------------------------------------------------------------

def _fake_panel():
    """只提供 lane 用到的那几面（消息流容器 + 活动坞 + 审批槽 + 一句状态行 + 空态同步）。

    子任务与后台服务的挂载点是**输入栏上方的活动坞**（`ActivityDock` 的
    `subtasks` / `background` 槽），不是消息流：它们是"现在正在发生什么"，不是助手说过
    的话。消息流（`conversation_layout`）在这几条用例里只作为"没有被撑开"的反面对照。

    审批卡的真实挂载点也不是消息流，而是输入栏上方那一格
    （`AssistantPanel._approval_panel_container` / `_approval_panel_layout`）：
    lane 往里 `addWidget` / `removeWidget`，收起时调 `hide_approval_card()`。
    面板本身必须是个 `QWidget`：`_setup_approval_shortcut` 要把页面级 Esc 快捷键
    挂成它的子对象（`QShortcut(key, panel)`），`SimpleNamespace` 挂不上。
    """
    from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

    from pet.assistant.activity_dock import ActivityDock

    panel = QWidget()
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.addWidget(QLabel("tail", body))
    activity = ActivityDock(panel)
    approval = QWidget()
    approval.setObjectName("assistant-approval-panel-container")
    approval_layout = QVBoxLayout(approval)
    approval_layout.setContentsMargins(0, 0, 0, 0)
    approval_layout.setSpacing(0)
    approval.hide()
    states = []
    panel.conversation_body = body
    panel.conversation_layout = layout
    panel.activity_dock = activity
    panel._approval_panel_container = approval
    panel._approval_panel_layout = approval_layout
    panel.hide_approval_card = approval.hide
    panel._scroll_to_bottom = lambda **kwargs: None
    panel._sync_empty_state = lambda: None
    # 面板还有一行「问题」（`ProblemNoticeMixin`）：审批答完要把 `PROBLEM_APPROVAL` 那条
    # 清掉。这个替身不是真面板，两个口子各给一行空实现——否则一条与它无关的
    # AttributeError 会把「答完之后卡要收掉」那句断言带偏。
    panel._set_problem = lambda *args, **kwargs: None
    panel._clear_problem = lambda *args, **kwargs: None
    panel._set_state = lambda text, **kwargs: states.append((text, kwargs))
    panel.states = states
    return panel, body, layout


# ---------------------------------------------------------------------------
# 6. child 的审批请求：同一个通道，写清是谁在问
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 7. 跨回合：后台（detached）child 留在坞里，并按**原父回合**续读
# ---------------------------------------------------------------------------

def _detached_info(task_id="task:7-0001", *, phase="running", result=None,
                   detached=True):
    """一行 `task.list` 的结构化事实（走真的 `TaskInfo.from_wire`）。"""
    from pet.harness_client.client import TaskInfo

    payload = {
        "taskId": task_id,
        "parentTurnId": "turn:t1",
        "childSessionId": "session:child",
        "workspaceMode": "shared",
        "phase": phase,
        "reservedRequests": 3,
        "lastProgress": None,
        "result": result,
        "detached": detached,
    }
    return TaskInfo.from_wire(payload)


class _OwnedClient:
    """`task.list` / `task.read` 的最小服务端：**按父回合核对所有权**，越权就拒。

    真服务端起这棵树（`task.list` 拿 parentTurnId + parentSessionId 核所有权）也是这条
    规矩：拿新回合的身份去读老回合的 child，一律 `-32042 not_your_child`。
    """

    def __init__(self, children, identity_of):
        self.children = {turn: list(rows) for turn, rows in children.items()}
        self.identity_of = identity_of
        self.lists: list = []
        self.reads: list = []

    def _owns(self, identity, turn_id):
        if self.identity_of(turn_id) != identity:
            raise RuntimeError("not_your_child（-32042）")

    def list_tasks(self, identity, *, turn_id=""):
        from types import SimpleNamespace

        self.lists.append((identity, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(children=tuple(self.children.get(turn_id, ())))

    def read_child(self, identity, task_id, *, turn_id=""):
        from types import SimpleNamespace

        self.reads.append((identity, task_id, turn_id))
        self._owns(identity, turn_id)
        return SimpleNamespace(task_id=task_id, parent_turn_id=turn_id)


class _Turn:
    def __init__(self, turn_id, identity):
        self.turn_id = _PRODUCT_TURN_ID
        self.harness_turn_id = turn_id
        self.identity = identity


def _wait(predicate, budget=10.0):
    """真事件循环 + 宽预算轮询：列表读取是**后台**的，答案要等它回来。"""
    from tests.assistant_qt_support import wait_for_qt

    return wait_for_qt(predicate, budget)


def _wait_task_read(lane, turn_id):
    """等到这一回合的后台列表读取落地（缓存里有它、并且没有在飞的读取）。"""
    return _wait(lambda: turn_id in lane._task_lists and not lane._task_read_busy)


def test_shared_status_words_use_the_same_running_and_completed_labels():
    from pet.assistant import jobs_ui, task_tree
    from pet.assistant.status_words import status_word

    assert jobs_ui.STATUS_LABELS["running"] == status_word("running") == "进行中"
    assert task_tree.STATUS_TEXT["settled"] == status_word("settled") == "已完成"
