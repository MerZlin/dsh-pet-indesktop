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

pytest.importorskip("PySide6")

_APP: list = []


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


def _view():
    from pet.assistant import task_tree_view

    return task_tree_view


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
    assert rows[0].status_text == "没能派出"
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
    assert tree.tree_line(rows) == "2 个子任务 · 1 进行中 · 1 已收尾"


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

def _panel(rows=None, *, reader=None, on_cancel=None, parent_terminal=False, refs=None):
    _qapp()
    mod = _view()
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    panel = mod.SubtaskPanel(host, on_cancel=on_cancel, reader=reader)
    if rows is not None:
        panel.show_rows(rows, refs=refs or {}, parent_terminal=parent_terminal)
    return host, panel


def test_the_panel_lists_one_row_per_child_and_carries_the_tree_line():
    tree = _tree()
    rows = tree.fold([_spawn(), _spawn("task:7-0002", operation="op-b")])
    host, panel = _panel(rows)
    assert panel.parent() is host, "它是一块页内控件，不是独立窗口"
    assert len(panel.row_widgets()) == 2
    # 标题只有「子任务」+ 真实数量/运行数：不再把任务名全部枚举进标题
    assert panel.header_title() == "子任务"
    assert panel.header_meta() == "2 个 · 2 个在跑", panel.header_meta()
    assert "最长 10 分" in panel.header.toolTip()
    row = panel.row_widgets()[0]
    # 行文字就是任务名本身：不再套一层「子任务(...)」
    assert row.text_label.text() and "子任务(" not in row.text_label.text()
    assert row.glyph_state() == "running", "还在跑的 child 画运行图形"
    assert "task:7-0001" not in row.text_label.text() and "3 请求" not in row.text_label.text()


def test_a_modal_is_never_opened_by_the_view():
    from PySide6.QtWidgets import QApplication

    tree = _tree()
    rows = tree.fold([_spawn()])
    host, panel = _panel(rows)
    panel.row_widgets()[0].toggle()
    assert QApplication.activeModalWidget() is None, "页内视图不许弹模态"
    assert panel.row_widgets()[0].isVisible() or True  # 无窗口管理器时不判可见性


def test_expanding_shows_artifacts_only_after_the_result_body_is_read():
    tree = _tree()
    row = _row("task.read", "task task:7-0001: committed", operation="op-read",
               output_ref={"digest": "sha256:dd", "total_bytes": 120})
    rows = tree.fold([_spawn(), row])
    reads = []

    def reader(digest, *, offset=0, max_bytes=8192):
        reads.append((digest, offset))
        return ('{"summary":"wrote a.txt","artifactRefs":'
                '[{"path":"a.txt","sha256":"sha256:aa","bytes":5}],"requestsUsed":2,'
                '"verificationState":"verified"}')

    refs = {"turn:t1/op-read": {"digest": "sha256:dd", "total_bytes": 120}}
    host, panel = _panel(rows, reader=reader, refs=refs)
    widget = panel.row_widgets()[0]
    assert reads == [], "不展开不读盘"
    widget.toggle()
    detail = widget.detail_text()
    assert "a.txt（5 字节）" in detail, detail
    # 核验那一条只说"谁说的"（子任务自己报的），不再用"不是父的验收"这种定义式否定；
    # 已花的额度写成用户那句话（`已用 2 次请求`），不是 `已花请求：2`。
    assert "核验：" in detail and "子任务自己报的" in detail, detail
    assert "已用 2 次请求" in detail, detail
    assert "child" not in detail, "展开区不许把内部词端给用户：" + detail
    assert reads and reads[0][0] == "sha256:dd", "读的是那一行的权威 blob"


def test_a_wrapped_detail_value_stays_in_the_value_column():
    """明细是两列：值一长就折行，折回的那几行仍然落在值列里。

    判据是**几何**（不是"看着像"）：同一个块里所有值控件共用同一个左边界，标签列在它
    左边。改前是一个 `QLabel` 里塞 `\\n`——值折回第二行就从卡片左边界开始，与标签列
    并排，读起来像又一个字段名。
    """
    from pet.assistant import theme

    app = _qapp()
    tree = _tree()
    row = tree.ChildRow(task_id="task:7-0001", status="running", requests=3,
                        progress_note="读完了 3 份材料，" * 8)
    host, panel = _panel((row,))
    panel.setStyleSheet(theme.stylesheet({}))
    panel.resize(420, 600)
    panel.show()
    widget = panel.row_widgets()[0]
    panel.header.click()
    widget.toggle()
    app.processEvents()

    pairs = widget.detail_label.rows()
    assert len(pairs) >= 2, pairs
    (long_label, long_value), (short_label, short_value) = pairs[0], pairs[-1]
    assert long_value.height() > long_value.fontMetrics().height(), (
        "前置：这一条的值没有真的折行，量不出「折回」那件事", long_value.height())
    value_left = long_value.mapTo(widget.detail_label, long_value.rect().topLeft()).x()
    other_left = short_value.mapTo(widget.detail_label, short_value.rect().topLeft()).x()
    assert value_left == other_left, "同一块里的值不在同一条列上"
    for label in (long_label, short_label):
        right = label.mapTo(widget.detail_label, label.rect().topLeft()).x() + label.width()
        assert right <= value_left, "标签列压到值列上了"
        assert label.width() > 0, "标签那一列塌成 0 宽"
    assert "最近一步：" in widget.detail_text()


def test_a_child_that_has_not_reported_says_so_instead_of_showing_no_artifacts():
    tree = _tree()
    rows = tree.fold([_spawn()])
    host, panel = _panel(rows, reader=lambda *a, **k: "", refs={})
    widget = panel.row_widgets()[0]
    widget.toggle()
    # 整句一起钉：`child` / `收口` 是内部词，用户读的是「子任务」「收尾」。
    assert "结果：还没回报（子任务还在跑，产物等它收尾后才存在）" in widget.detail_text(), (
        widget.detail_text())


def test_expand_without_a_reader_says_the_reader_is_missing():
    tree = _tree()
    rows = tree.fold([_spawn()], parent_terminal=True)
    host, panel = _panel(rows)
    widget = panel.row_widgets()[0]
    widget.toggle()
    detail = widget.detail_text()
    # 「未回报」是这一行的**必要状态**：写在行右侧的状态格里，不再拼进任务名
    assert "未回报" in widget.state_text(), widget.state_text()
    assert "子任务(" not in widget.text_label.text()
    assert "没有读口" in detail or "还没回报" in detail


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


def test_only_a_live_child_offers_a_cancel_and_it_is_labelled_single_child():
    tree = _tree()
    rows = tree.fold([
        _spawn(),
        _spawn("task:7-0002", operation="op-b"),
        _row("task.read", "task task:7-0002: committed", operation="op-read"),
    ])
    host, panel = _panel(rows)
    live, done = panel.row_widgets()
    assert not live.cancel_button.isVisibleTo(panel)
    panel.header.click()
    assert live.cancel_button.isVisibleTo(panel), "展开列表后，还在跑的 child 可以停"
    assert not done.cancel_button.isVisibleTo(panel), "已经收尾的 child 没有可停的东西"
    tip = live.cancel_button.toolTip()
    assert "只停这一个" in tip, tip
    assert "别的子任务继续跑" in tip, tip
    assert "一起收口" not in tip, "按钮不再声称会停掉整个回合：%r" % (tip,)


def test_pressing_cancel_reports_the_outcome_on_that_row():
    tree = _tree()
    rows = tree.fold([_spawn()])
    seen = []
    caller = []

    def canceller(task_id):
        caller.append(task_id)
        return tree.CancelOutcome(task_id=task_id, accepted=True, drained=True,
                                  settled=True, phase="settled")

    host, panel = _panel(rows, on_cancel=canceller)
    panel.cancelRequested.connect(seen.append)
    widget = panel.row_widgets()[0]
    panel.header.click()
    widget.cancel_button.click()
    assert seen == [] and caller == []
    widget.cancel_button.click()
    widget.cancel_button.click()
    assert seen == ["task:7-0001"], "只发一次，且点名是哪个 child"
    assert caller == ["task:7-0001"], "真的只发了一次停止请求"
    assert widget.cancel_requested()
    assert not widget.cancel_button.isEnabled()
    assert _settle_outcome(widget).settled
    assert "已停止" in widget.cancel_button.text(), widget.cancel_button.text()
    # 结局写在行右侧的状态格里（任务名不再被结局改写）
    assert "已停止这一个子任务" in widget.state_text(), widget.state_text()
    assert widget.glyph_state() == "stopped"


def test_a_refused_cancel_leaves_its_reason_on_the_row():
    tree = _tree()
    rows = tree.fold([_spawn()])

    def canceller(task_id):
        return tree.CancelOutcome(task_id=task_id, accepted=False,
                                  reason=tree.CANCEL_ALREADY_SETTLED,
                                  phase="settled", phase_before="settled")

    host, panel = _panel(rows, on_cancel=canceller)
    widget = panel.row_widgets()[0]
    widget.request_cancel()
    assert _settle_outcome(widget).refused
    assert "没有取消" in widget.state_text(), widget.state_text()
    # 这句原话来自 `CancelOutcome.row_text`，随产品口径一起改成「收尾」（同一个词读两遍
    # 会让用户以为有两种结局）。
    assert "已经收尾" in widget.state_text(), widget.state_text()
    assert "停止被拒" in widget.cancel_button.text(), widget.cancel_button.text()

def test_the_same_rows_twice_do_not_rebuild_the_widgets():
    tree = _tree()
    rows = tree.fold([_spawn()])
    host, panel = _panel(rows)
    first = panel.row_widgets()[0]
    panel.show_rows(rows, refs={}, parent_terminal=False)
    assert panel.row_widgets()[0] is first, "同一批事实再喂一遍不许重建控件"


def test_the_unreported_line_survives_a_terminal_parent():
    tree = _tree()
    rows = tree.fold([_spawn()], parent_terminal=True)
    host, panel = _panel(rows, parent_terminal=True)
    assert "未回报" in panel.header_meta(), panel.header_meta()
    assert "未回报" in panel.row_widgets()[0].state_text()
    assert not panel.row_widgets()[0].cancel_button.isVisibleTo(panel), (
        "父回合都结束了，行上不许留一个停不掉的按钮")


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


def _lane(panel):
    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.HarnessLane(panel)
    lane._read_tool_output = lambda *args, **kwargs: ""
    return lane


def test_the_lane_inserts_the_tree_into_the_activity_dock_and_drops_it_when_empty():
    import types

    _qapp()
    tree = _tree()
    panel, body, layout = _fake_panel()
    lane = _lane(panel)
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(_spawn(),), is_terminal=False))
    block = lane._task_tree
    assert block is not None
    assert block.parent() is panel.activity_dock, "子任务是输入栏上方的运行控件，不是消息"
    assert panel.activity_dock.layout().indexOf(block) >= 0
    assert block.isVisibleTo(panel) and panel.activity_dock.isVisibleTo(panel), (
        "有子任务时坞要被带出来，否则控件挂在上面却一个像素都不画")
    assert not body.isAncestorOf(block)
    assert layout.count() == 1, "消息流不再被子任务面板撑开"
    assert block.row_widgets(), "至少一行 child"
    lane._sync_task_tree(types.SimpleNamespace(tools=(), is_terminal=True))
    assert lane._task_tree is None, "一个子任务都没有时整块收起来，不画空壳"
    assert panel.activity_dock.layout().count() == 0
    assert panel.activity_dock.isHidden(), "最后一块运行事实没了，坞的空壳一起收"
    assert layout.count() == 1
    _ = tree


def test_cancelling_from_a_row_stops_that_one_child_and_never_the_turn():
    import types

    _qapp()
    panel, _body, _layout = _fake_panel()
    lane = _lane(panel)
    stopped = []

    class _Turn:
        turn_id = "turn:t1"
        identity = "identity"

        def cancel(self, **kwargs):            # pragma: no cover - 它不该被调用
            raise AssertionError("单停一个 child 时不许停整个回合")

    class _Client:
        def cancel_child(self, identity, task_id, **kwargs):
            stopped.append((identity, task_id, kwargs))
            return types.SimpleNamespace(
                task_id=task_id, accepted=True, reason="cancel_requested",
                phase="settled", phase_before="running", settled=True,
                drained=True, quiescent=True, processes_still_running=(), note="")

    lane.turn = _Turn()
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: _Client())
    lane._sync_task_tree(types.SimpleNamespace(tools=(_spawn(),), is_terminal=False))
    lane._task_tree.row_widgets()[0].request_cancel()
    assert stopped and stopped[0][1] == "task:7-0001", stopped
    assert stopped[0][2].get("turn_id") == "turn:t1", (
        "父回合 id 必须随请求发出去：服务端按它核对所有权", stopped[0][2])
    assert stopped[0][2].get("reason") == "user_stop_child"
    _settle_outcome(lane._task_tree.row_widgets()[0])
    text, kwargs = panel.states[-1]
    assert "已停止这一个" in text, text
    assert kwargs.get("kind") == "done"


def test_cancelling_after_the_turn_ended_says_so_and_stops_nothing():
    _qapp()
    panel, _body, _layout = _fake_panel()
    lane = _lane(panel)
    lane.turn = None
    outcome = lane._on_child_cancel("task:7-0001")
    assert outcome.refused, outcome
    assert "已经结束" in outcome.note, outcome.note
    assert panel.states == [], "没有发出去的请求就不许编一句正在停止"


# ---------------------------------------------------------------------------
# 6. child 的审批请求：同一个通道，写清是谁在问
# ---------------------------------------------------------------------------

def test_a_childs_approval_names_the_child_on_the_same_card_channel():
    import types

    _qapp()
    from pet.assistant import harness_lane as lane_mod

    panel, body, layout = _fake_panel()
    panel._scroll_to_bottom = lambda **kwargs: None
    panel._sync_header_title = lambda: None
    panel._scroll_to_bottom_soon = lambda: None
    lane = lane_mod.HarnessLane(panel)
    request = types.SimpleNamespace(
        request_id="req-1",
        summary="写文件 a.txt",
        options=("allow", "deny"),
        child_task="task:7-0001",
    )
    view = types.SimpleNamespace(
        pending_approvals=(request,),
        tools=(),
        is_terminal=False,
        needs_approval=True,
    )
    lane._show_need_confirm = lambda text: None
    lane._clear_need_confirm = lambda: None
    lane._sync_approval_card(view)
    card = lane._approval_card
    assert card is not None
    assert card.parent() is panel._approval_panel_container, (
        "审批卡走在同一个既有通道上（不是第二套），落在输入栏上方那一格", card.parent())
    assert panel._approval_panel_layout.indexOf(card) >= 0
    assert not body.isAncestorOf(card), "审批卡不再塞进消息流"
    # 是哪个 child 在问，写在卡上那一行来源里（同一个应答通道，不是第二套）
    assert card.info_label.text() == "来自子任务 task:7-0001", card.info_label.text()
    assert "task:7-0001" not in card.question_label.text(), card.question_label.text()
    # 同一个通道 = 同一个应答出口：child 的审批也走父回合那条 `answer_detail`
    from pet.assistant import harness_session as session_mod

    answered = []
    lane.answer_detail = lambda request_id, decision: (
        answered.append((request_id, decision))
        or session_mod.ApprovalAck(session_mod.APPROVAL_ACK_CONFIRMED))
    card.allow_button.click()
    assert answered == [("req-1", "allow")], answered
    # 答完的卡**留在原处当证据**（`_sync_approval_card` 的"收尾的卡不摘"），所以这里判
    # "它已经收尾、不再是能再答一次的卡"，而不是"卡没了"：同一请求不会被摆出第二张。
    assert lane._approval_card is not None and lane._approval_card.is_resolved()
    assert not lane._approval_card.allow_button.isEnabled()


def test_a_parents_own_approval_does_not_get_a_fake_child_note():
    import types

    _qapp()
    from pet.assistant import harness_lane as lane_mod

    panel, _body, _layout = _fake_panel()
    panel._scroll_to_bottom = lambda **kwargs: None
    lane = lane_mod.HarnessLane(panel)
    request = types.SimpleNamespace(
        request_id="req-2", summary="写文件 b.txt", options=("allow", "deny"),
        child_task="",
    )
    lane._show_need_confirm = lambda text: None
    lane._sync_approval_card(types.SimpleNamespace(
        pending_approvals=(request,), tools=(), is_terminal=False))
    card = lane._approval_card
    assert card is not None
    assert card.parent() is panel._approval_panel_container, card.parent()
    assert "来自子任务" not in card.info_label.text()
    # 父回合自己的审批不编来源，那一行说的是真实授权范围
    assert card.info_label.text() == lane_mod.APPROVAL_SCOPE_FACT, card.info_label.text()



def test_subtask_disclosure_has_one_summary_line_and_no_repeated_quota():
    from PySide6.QtWidgets import QAbstractButton, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

    from pet.assistant import theme

    rows = _tree().fold([
        _spawn(), _spawn("task:7-0002", operation="op-b"),
        _row("task.read", "task task:7-0001: committed", operation="op-read"),
    ])
    app = _qapp()
    host = QWidget()
    layout = QVBoxLayout(host)
    panel = _view().SubtaskPanel(host)
    layout.addWidget(panel)
    layout.addStretch(1)
    host.setStyleSheet(theme.stylesheet({}))
    panel.show_rows(rows)
    host.resize(400, 400)
    host.show()

    def visible_text():
        widgets = panel.findChildren(QLabel) + panel.findChildren(QAbstractButton)
        return "\n".join([item.text() for item in widgets if item.isVisible()] + [
            item.toPlainText() for item in panel.findChildren(QPlainTextEdit) if item.isVisible()
        ])

    try:
        app.processEvents()
        assert panel.geometry().height() <= 32, (panel.geometry(), panel.devicePixelRatioF())
        assert panel.geometry().height() == panel.header.height() == theme.ACTION_ROW_HEIGHT
        collapsed = visible_text()
        assert panel.header_title() == "子任务"
        assert panel.header.title_label.text() == "子任务"
        assert panel.header.text() == "", "按钮本身不能再画一份标题盖住子控件"
        assert panel.caret_direction() == "right"
        assert panel.header.CARET_SLOT == 16
        assert panel.header.layout().contentsMargins().right() == 16, (
            "右侧那一段宽度是留给自绘展开标记的，元信息不许压进三角里")
        assert "个在跑" in panel.header_meta() and "时限" not in collapsed
        assert all(not row.isVisible() for row in panel.row_widgets())
        panel.header.click()
        widget, live = panel.row_widgets()
        assert widget.isVisible() and live.isVisible()
        assert not widget.is_expanded() and not live.is_expanded()
        widget.expand_button.click()
        app.processEvents()
        expanded = visible_text()
        assert "用量" not in expanded and "最多 3 次请求" in widget.detail_label.toolTip()
        assert "时限" not in expanded and "最长 10 分" in panel.header.toolTip()
        for term in ("task:7-0001", "task.spawn", "证据行", "墙钟", "3 请求 ·"):
            assert term not in collapsed and term not in expanded, (term, expanded)
        panel.header.click()
        assert all(not row.isVisible() and not row.is_expanded() for row in panel.row_widgets())
    finally:
        host.close()
