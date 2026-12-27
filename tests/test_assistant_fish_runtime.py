# -*- coding: utf-8 -*-
"""F3 Task 3：鱼群活动坞的**完成态**——角色、排队、最近一步、整批停止。

前两轮把执行链接上了（F3 Task 1 批量派发、Task 2 排队与补位），活动坞却还只会画
"一个 child 一行状态"：排队中的 child 在标题上被算成"已结束"，角色/执行模型/它自己上报的
最近一步一个都不显示，"全部停止"根本不存在。这一份钉的是**界面上的事实**：

1. **排队不是"在跑"，更不是"已结束"**：`queued` 单独一格，标题那条 meta 由行自己数出来
   （在跑 / 排队 / 未回报 / 已完成），一个数都不许反推；全 queued 的批次不出现"已结束"。
2. **角色、执行模型、最近一步都从快照读**：`task.list` 一行里的 `role`/`identity`/
   `lastProgress` 是唯一来源；进度与原话（读/停那次调用的摘要）是两个槽，不互相覆盖；
   角色后来被改名/删掉，历史行照旧写当时那个名字，**不写"已删除"**，也不查当前目录。
3. **只有有角色时才叫「鱼群」**：普通子任务还是「子任务」，没有角色就没有角色那一行。
4. **整批停止**：列表底一行逐项走同一个 `task.cancel`（不新增 RPC、不新增终态），
   再把"全部 / 部分 / 超时"汇总成一句。
5. **重画不等于重新问**：角色 / 进度 / 模型变了要重画，但同一条 child 同一次展开
   只许一条 `task.read` 在飞，不因为它报了一步进度就每帧再问一次。

排队与批量两种 `task.spawn` 摘要（`pet-tools` 产出）不再是"读不懂的一行"：排队的带真 id，
批量的一行 id 都没有（逐项 id 在结果体的 `items[]` 里，由 `task.list` 给出）。
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

_APP: list = []

#: `pet-tools` 真实产出的两种摘要（排队单派 / 批量），逐字抄来当输入。
QUEUED_SUMMARY = (
    "child task:7-0003 is queued: every slot is busy. It starts by itself when one frees, "
    "in the order the jobs were asked for; nothing is reserved for it yet")
BATCH_SUMMARIES = (
    "2 children are running",
    "1 children are running and 2 are queued for a free slot (they start in the order you asked)",
    "1 of 3 children started; the rest say why they did not",
)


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


def _row(tool, summary, *, outcome="succeeded", operation="op-1", turn="turn:t1"):
    return {"tool_name": tool, "summary": summary, "outcome": outcome,
            "operation_id": operation, "turn_id": turn, "output_ref": {}}


def _spawn(task_id="task:7-0001", *, requests=3, wall=600_000, tool=300_000,
           operation="op-spawn"):
    return _row(
        "task.spawn",
        f"child {task_id} is spawned ({requests} request(s) reserved, {wall} ms wall clock, "
        f"{tool} ms tool time)",
        operation=operation)


def _task_info(**overrides):
    """一行 `task.list` 的结构化事实（走真的 `TaskInfo.from_wire`，不手搓 ChildRow）。"""
    from pet.harness_client.client import TaskInfo

    payload = {
        "taskId": "task:7-0001",
        "parentTurnId": "turn:t1",
        "childSessionId": "session:child",
        "workspaceMode": "shared",
        "phase": "running",
        "reservedRequests": 3,
        "lastProgress": None,
        "result": None,
    }
    payload.update(overrides)
    return TaskInfo.from_wire(payload)


def _role(role_id="executor", name="力工肥鱼", kind="executor", model="work-model"):
    return {"roleId": role_id, "name": name, "kind": kind,
            "modelRef": {"connectionId": "conn:work", "modelId": model}}


def _fish_info(task_id="task:7-0001", *, phase="running", role=None, model="work-model",
               progress=None, result=None, detached=False):
    return _task_info(
        taskId=task_id, phase=phase,
        role=_role() if role is None else role,
        identity={"provider": "openai_chat", "connectionId": "conn:work",
                  "modelId": model, "protocol": "openai_chat", "configRevision": 4},
        lastProgress=progress,
        result=result,
        detached=detached,
    )


def _panel(rows=None, *, child_reader=None, reader=None, on_cancel=None):
    _qapp()
    from PySide6.QtWidgets import QWidget

    mod = _view()
    host = QWidget()
    panel = mod.SubtaskPanel(host, on_cancel=on_cancel, reader=reader,
                             child_reader=child_reader)
    if rows is not None:
        panel.show_rows(tuple(rows))
    return host, panel


def _wait(predicate, *, timeout=10.0):
    """真的事件循环 + 宽预算轮询（工作线程的回音要走队列连接）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or _qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    raise AssertionError("等的那件事没有发生")


# ---------------------------------------------------------------------------
# 1. 传输层：role / identity / lastProgress / queued 一个都不许丢
# ---------------------------------------------------------------------------

def test_task_info_keeps_the_role_the_identity_and_the_last_step():
    info = _fish_info(progress={"note": "读完了 3 份材料", "atMs": 1_700_000_000_000,
                                "spentByChild": 2})
    assert info.queued is False
    assert info.role_id == "executor" and info.role_name == "力工肥鱼"
    assert info.role_kind == "executor"
    assert info.progress_note == "读完了 3 份材料"
    assert info.execution_model_id == "work-model", "身份里的 modelId 是它真跑的那个"


def test_the_execution_model_falls_back_to_the_role_reference():
    """身份还没记下时退回角色声明的那个模型；两者都没有就是空串（不是编一个名字）。"""
    from pet.harness_client.client import TaskInfo

    without_identity = TaskInfo.from_wire({"taskId": "task:1", "phase": "queued",
                                           "role": _role()})
    assert without_identity.execution_model_id == "work-model"
    assert without_identity.role_name == "力工肥鱼"
    bare = TaskInfo.from_wire({"taskId": "task:2", "phase": "running"})
    assert bare.execution_model_id == "" and bare.role is None and bare.identity is None


def test_a_queued_phase_is_its_own_word():
    from pet.harness_client.client import TaskInfo

    info = TaskInfo.from_wire({"taskId": "task:1", "phase": "queued"})
    assert info.queued is True
    assert TaskInfo.from_wire({"taskId": "task:2", "phase": "running"}).queued is False


def test_detached_is_a_structured_fact_and_defaults_to_false():
    """后台授权只从结构化行读：老服务端没有这个键 ⇒ False，不是"猜一个后台"。"""
    assert _task_info(phase="running").detached is False
    assert _task_info(phase="queued", detached=True).detached is True


# ---------------------------------------------------------------------------
# 1b. 父回合收尾之后的 detached child：真实阶段，不是「未回报」
# ---------------------------------------------------------------------------

def test_a_plain_child_still_reads_as_unreported_after_the_parent_ended():
    rows = _tree().reconcile([_fish_info("task:7-0001", phase="running")],
                             parent_terminal=True)
    assert rows[0].status == "unreported", "老默认不变：没人回报的活不许画成在跑"


def test_a_detached_background_child_keeps_its_running_phase_after_the_parent_ended():
    tree = _tree()
    rows = tree.reconcile([_fish_info("task:7-0001", phase="running", detached=True)],
                          parent_terminal=True)
    assert rows[0].status == "running", "被授权的后台活是真的在跑，不是未回报"
    assert rows[0].is_live and tree.live_count(rows) == 1
    assert "后台" in rows[0].line_text, rows[0].line_text
    assert "未回报" not in tree.tree_line(rows, parent_terminal=True)


def test_a_detached_child_that_is_still_queued_is_not_finished_and_not_unreported():
    tree = _tree()
    rows = tree.reconcile([_fish_info("task:7-0002", phase="queued", detached=True)],
                          parent_terminal=True)
    assert rows[0].status == "queued"
    assert rows[0].is_queued and not rows[0].is_live
    assert "后台" in rows[0].line_text, rows[0].line_text
    assert "已结束" not in tree.tree_line(rows, parent_terminal=True)


def test_a_detached_row_missing_from_one_list_frame_is_not_downgraded_to_unreported():
    tree = _tree()
    previous = tree.reconcile([_fish_info("task:7-0001", phase="running", detached=True)])
    rows = tree.reconcile([], previous=previous, parent_terminal=True)
    assert rows[0].status == "running", "列表这一帧没提到它，不等于它没在跑"

    prior = tree.fold([_spawn()])[0]
    structured = tree.reconcile([_fish_info("task:7-0001", detached=True)])
    merged = tree.supplement([prior], structured=structured)
    assert merged[0].detached, "摘要补行不许把结构化行里的后台标记抹掉"


def test_a_terminal_tree_marks_the_detached_row_as_background_on_the_row():
    rows = _tree().reconcile([
        _fish_info("task:7-0001", phase="running", detached=True),
        _fish_info("task:7-0002", phase="queued", detached=True),
        _fish_info("task:7-0003", phase="running"),
    ], parent_terminal=True)
    host, panel = _panel(rows)
    widgets = panel.row_widgets()
    assert widgets[0].state_text() == "后台", "在跑的后台行要直说，不留一个幽灵"
    assert "后台" in widgets[1].state_text(), widgets[1].state_text()
    assert widgets[2].row().status == "unreported" and widgets[2].state_text() != "后台", (
        "没有 detach 的活仍旧按未回报处理")
    host.deleteLater()


# ---------------------------------------------------------------------------
# 2. 折叠：排队单派与批量摘要是"读得懂"，不是"读不懂"
# ---------------------------------------------------------------------------

def test_a_queued_spawn_becomes_a_queued_child_and_a_batch_line_is_not_unreadable():
    tree = _tree()
    rows = tree.fold([_row("task.spawn", QUEUED_SUMMARY)]
                     + [_row("task.spawn", summary, operation=f"op-batch-{index}")
                        for index, summary in enumerate(BATCH_SUMMARIES)])
    assert [row.status for row in rows] == ["queued"], [row.status for row in rows]
    assert rows[0].task_id == "task:7-0003", "排队的摘要有真 id，它就是那个 child"
    assert rows[0].is_queued and not rows[0].is_live
    assert all(row.status != "unreadable" for row in rows), "批量摘要不是一个 child"


def test_a_queued_child_is_stoppable_but_is_not_counted_as_running():
    tree = _tree()
    rows = tree.fold([_row("task.spawn", QUEUED_SUMMARY)])
    child = rows[0]
    assert child.is_stoppable, "排队中的也能停（服务端按 id 取消，不需要它先起）"
    assert tree.live_count(rows) == 0 and tree.queued_count(rows) == 1
    assert "排队" in tree.tree_line(rows), tree.tree_line(rows)
    # 否定式断言必须跟着产品那个词走：终态词已经统一成「收尾」，这里若还写「已收口」，
    # 这一句会永远为真——扣分点变成摆设。
    assert "已收尾" not in tree.tree_line(rows), "排队中的不是已收尾"


# ---------------------------------------------------------------------------
# 3. 标题：三个真实计数，全排队不许说"已结束"
# ---------------------------------------------------------------------------

def test_an_all_queued_batch_never_reads_as_finished():
    tree = _tree()
    rows = tree.reconcile([_fish_info("task:7-0001", phase="queued"),
                           _fish_info("task:7-0002", phase="queued")])
    host, panel = _panel(rows)
    assert panel.header_meta() == "2 个，2 个待开始", panel.header_meta()
    assert "已结束" not in panel.header_meta()
    assert panel.header_state() == "pending", "排队还没开始跑，画待办图形"
    assert all(not row.is_live for row in rows)
    host.deleteLater()


def test_the_title_counts_running_and_queued_side_by_side():
    rows = _tree().reconcile([
        _fish_info("task:7-0001", phase="running"),
        _fish_info("task:7-0002", phase="queued"),
        _fish_info("task:7-0003", phase="queued"),
        _fish_info("task:7-0004", phase="settled",
                   result={"status": "committed", "resultRevision": 1}),
    ])
    host, panel = _panel(rows)
    assert panel.header_meta() == "4 个，1 个在跑，2 个待开始，1 个待合入", panel.header_meta()
    assert panel.header_state() == "running", "有在跑的就是在跑（排队跟在跑并存）"
    host.deleteLater()


def test_a_fully_delivered_batch_reports_the_done_count_not_a_verdict():
    rows = _tree().reconcile([
        _fish_info("task:7-0001", phase="settled",
                   result={"status": "committed", "resultRevision": 1}),
        _fish_info("task:7-0002", phase="settled",
                   result={"status": "committed", "resultRevision": 1}),
    ])
    host, panel = _panel(rows)
    assert panel.header_meta() == "2 个，2 个待合入", panel.header_meta()
    host.deleteLater()


# ---------------------------------------------------------------------------
# 4. 最近一步与原话是两个槽（不互相吃掉）
# ---------------------------------------------------------------------------

def test_the_last_step_and_the_original_note_do_not_eat_each_other():
    tree = _tree()
    previous = tree.fold([
        _spawn(),
        _row("task.cancel", "task task:7-0001: cancellation requested", operation="op-cancel"),
    ])
    assert previous[0].note, "取消那次调用的原话先记下"

    info = _task_info(phase="running",
                      lastProgress={"note": "读完了 3 份材料", "atMs": 1_700_000_000_000})
    rows = tree.reconcile([info], previous=previous)
    assert rows[0].progress_note == "读完了 3 份材料"
    assert rows[0].note == "cancellation requested", "进度不许把取消原话挤掉"

    # 反方向：下一帧没带 lastProgress，已经报过的进度也不许消失。
    rows_again = tree.reconcile([_task_info(phase="running")], previous=rows)
    assert rows_again[0].progress_note == "读完了 3 份材料"
    assert rows_again[0].note == "cancellation requested"


def test_a_child_that_never_reported_a_step_writes_no_last_step_line():
    rows = _tree().reconcile([_fish_info()])
    assert rows[0].progress_note == ""
    host, panel = _panel(rows)
    widget = panel.row_widgets()[0]
    widget.toggle()
    assert "最近一步" not in widget.detail_text(), widget.detail_text()
    host.deleteLater()


def test_an_expanded_fish_row_shows_role_model_and_last_step():
    rows = _tree().reconcile([_fish_info(progress={"note": "读完了 3 份材料",
                                                  "atMs": 1_700_000_000_000})])
    host, panel = _panel(rows)
    widget = panel.row_widgets()[0]
    widget.toggle()
    detail = widget.detail_text()
    assert "角色：力工肥鱼（力工）" in detail, detail
    assert "执行模型：work-model" in detail, detail
    assert "最近一步：读完了 3 份材料" in detail, detail
    host.deleteLater()


def test_a_missing_execution_model_is_stated_as_unrecorded_not_guessed():
    rows = _tree().reconcile([_task_info(
        phase="running",
        role={"roleId": "custom-1", "name": "中文润色", "kind": "custom", "modelRef": None},
        identity={"provider": "openai_chat"})])
    assert rows[0].model_id == "", "身份里没有 modelId、角色也没写 ⇒ 不知道"
    host, panel = _panel(rows)
    widget = panel.row_widgets()[0]
    widget.toggle()
    assert "执行模型：未记录" in widget.detail_text(), widget.detail_text()
    host.deleteLater()


# ---------------------------------------------------------------------------
# 5. 「鱼群」只在有角色时；历史只用快照
# ---------------------------------------------------------------------------

def test_a_plain_child_keeps_the_subtask_title_and_has_no_role_line():
    rows = _tree().reconcile([_task_info(phase="running")])
    host, panel = _panel(rows)
    assert panel.header_title() == "子任务"
    widget = panel.row_widgets()[0]
    widget.toggle()
    assert "角色：" not in widget.detail_text(), widget.detail_text()
    host.deleteLater()


def test_a_fish_child_is_titled_as_the_school_and_shows_the_role_name():
    rows = _tree().reconcile([_fish_info(), _fish_info("task:7-0002", phase="queued")])
    host, panel = _panel(rows)
    assert panel.header_title() == "鱼群", panel.header_title()
    widgets = panel.row_widgets()
    names = [widget.text_label.text() for widget in widgets]
    assert names == ["力工肥鱼", "力工肥鱼"], names
    assert "待开始" in panel.row_widgets()[1].state_text()
    host.deleteLater()


def test_the_queued_word_has_real_room_on_the_row():
    """行右侧那一格真的画出来（不是只 `setText` 了却拿到 0 宽）。"""
    _qapp()
    from PySide6.QtWidgets import QWidget

    rows = _tree().reconcile([_fish_info("task:7-0001", phase="running"),
                              _fish_info("task:7-0002", phase="queued")])
    host = QWidget()
    host.resize(900, 400)
    panel = _view().SubtaskPanel(host)
    panel.resize(900, 300)
    panel.show_rows(rows)
    panel.header.click()
    host.show()
    _wait(lambda: panel.row_widgets()[1].state_label.width() > 0)
    assert panel.row_widgets()[1].state_label.text() == "待开始"
    assert panel.row_widgets()[1].state_label.width() >= 30, (
        f"排队中那一格拿到 {panel.row_widgets()[1].state_label.width()}px，等于没画")
    host.close()
    host.deleteLater()


def test_history_keeps_the_role_name_it_was_spawned_with():
    """角色改名/删掉之后，历史行照旧写当时那个名字，也不出现"已删除"这种判断。"""
    tree = _tree()
    previous = tree.reconcile([_fish_info()])
    assert previous[0].role_name == "力工肥鱼"
    renamed = tree.reconcile(
        [_fish_info(role=_role(name="改名后的鱼"))], previous=previous)
    assert renamed[0].role_name == "力工肥鱼", "改名不改写历史"
    dropped = tree.reconcile(
        [_task_info(phase="running",
                    identity={"modelId": "work-model"})], previous=previous)
    assert dropped[0].role_name == "力工肥鱼", "这一帧不带 role 也不许把角色抹掉"
    host, panel = _panel(dropped)
    widget = panel.row_widgets()[0]
    widget.toggle()
    text = " ".join((panel.header_title(), widget.text_label.text(), widget.detail_text()))
    assert "已删除" not in text and "已停用" not in text, text


def test_the_tree_layers_never_look_at_the_current_role_catalogue():
    """历史只用快照：这两层既不 import `fish_catalog`，也不读 `fishSchool`。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for relative in ("pet/assistant/task_tree.py", "pet/assistant/task_tree_view.py"):
        text = (root / relative).read_text(encoding="utf-8")
        assert "import fish_catalog" not in text, relative
        assert ".fish_catalog" not in text, relative
        assert "fishSchool" not in text, relative


# ---------------------------------------------------------------------------
# 6. 重画不等于重新问
# ---------------------------------------------------------------------------

def _child_view(task_id):
    from pet.harness_client.client import ChildTaskView

    return ChildTaskView.from_wire({
        "taskId": task_id, "parentTurnId": "turn:t1", "phase": "running",
        "toolCallsKnown": True,
        "toolCalls": [{"tool": "fs.read", "target": "项目笔记.md",
                       "outcome": "succeeded", "durationMs": 12}],
    })


def test_a_role_or_progress_change_redraws_without_asking_the_child_again():
    reads: list = []

    def child_reader(task_id):
        reads.append(task_id)
        return _child_view(task_id)

    rows = _tree().reconcile([_fish_info()])
    host, panel = _panel(rows, child_reader=child_reader)
    widget = panel.row_widgets()[0]
    widget.toggle()
    _wait(lambda: widget.child_view() is not None)
    assert reads == ["task:7-0001"], reads

    # 同一状态、只多了"最近一步"、执行模型也换了身份：必须重画，但不许再问一次。
    updated = _tree().reconcile(
        [_fish_info(model="review-model",
                    progress={"note": "正在写待办", "atMs": 1_700_000_001_000})],
        previous=rows)
    panel.show_rows(updated)
    _wait(lambda: "最近一步" in widget.detail_text())
    assert "最近一步：正在写待办" in widget.detail_text(), widget.detail_text()
    assert "执行模型：review-model" in widget.detail_text(), widget.detail_text()
    assert reads == ["task:7-0001"], f"重画不许每帧再问一次：{reads}"
    host.deleteLater()


# ---------------------------------------------------------------------------
# 7. 整批停止：逐项同一个 task.cancel + 一句汇总
# ---------------------------------------------------------------------------

def _stop_all(panel, *, timeout=10.0):
    """点两次「全部停止」（第二下是确认），等汇总落地。"""
    panel.header.click()
    button = panel.stop_all_button
    assert button.isVisibleTo(panel), "展开列表底部要有这一行"
    button.click()
    button.click()
    _wait(lambda: panel.stop_all_note_text() != "", timeout=timeout)
    return panel.stop_all_note_text()


def test_stop_all_cancels_every_stoppable_row_once_and_summarizes_the_batch():
    tree = _tree()
    calls: list = []

    def canceller(task_id):
        calls.append(task_id)
        return tree.CancelOutcome(task_id=task_id, accepted=True, drained=True,
                                  settled=True, phase="settled")

    rows = tree.reconcile([
        _fish_info("task:7-0001", phase="running"),
        _fish_info("task:7-0002", phase="queued"),
        _fish_info("task:7-0003", phase="settled",
                   result={"status": "committed", "resultRevision": 1}),
    ])
    host, panel = _panel(rows, on_cancel=canceller)
    seen: list = []
    panel.stopAllResolved.connect(lambda text, ok: seen.append((text, ok)))
    text = _stop_all(panel)
    assert calls == ["task:7-0001", "task:7-0002"], "排队的也停，已收尾的不打扰"
    # 整句按「收尾」钉：措辞是产品口径的一部分（展开区、状态词、批量停止三处同一个词）。
    assert text == "已停止全部 2 个子任务（服务端逐个确认收尾）", text
    assert seen and seen[-1] == (text, True), seen
    assert all("已停止" in widget.cancel_button.text()
               for widget in panel.row_widgets()[:2])
    host.deleteLater()


def test_stop_all_says_partially_when_some_rows_did_not_settle():
    tree = _tree()
    outcomes = {
        "task:7-0001": tree.CancelOutcome(task_id="task:7-0001", accepted=True,
                                          drained=True, settled=True, phase="settled"),
        "task:7-0002": tree.CancelOutcome(task_id="task:7-0002", accepted=True,
                                          drained=False, settled=False, phase="running"),
        "task:7-0003": tree.CancelOutcome(task_id="task:7-0003", accepted=False,
                                          reason=tree.CANCEL_ALREADY_SETTLED,
                                          phase="settled"),
    }

    def canceller(task_id):
        return outcomes[task_id]

    rows = tree.reconcile([_fish_info("task:7-0001"),
                           _fish_info("task:7-0002"),
                           _fish_info("task:7-0003", phase="queued")])
    host, panel = _panel(rows, on_cancel=canceller)
    seen: list = []
    panel.stopAllResolved.connect(lambda text, ok: seen.append((text, ok)))
    text = _stop_all(panel)
    assert text.startswith("已停止 1 个（共 3 个）"), text
    assert "超时" in text and "被拒" in text, text
    assert seen and seen[-1][1] is False, "部分停成不许报成全部"
    host.deleteLater()


def test_stop_all_text_covers_all_partial_and_timeout_arithmetic():
    tree = _tree()

    def outcome(task_id, *, accepted=True, settled=False, drained=True):
        return tree.CancelOutcome(task_id=task_id, accepted=accepted, settled=settled,
                                  drained=drained)

    assert tree.stop_all_text([]) == "没有正在跑或排队的子任务"
    assert "全部 2 个" in tree.stop_all_text([outcome("a", settled=True),
                                              outcome("b", settled=True)])
    partial = tree.stop_all_text([outcome("a", settled=True), outcome("b", drained=False)])
    assert "已停止 1 个（共 2 个）" in partial and "超时" in partial, partial
    requested = tree.stop_all_text([outcome("a")])
    # 这一句按「收尾」断言：这个子串就是产品对用户说的那句话，换的口径必须一起换。
    assert "请求停止全部 1 个" in requested and "没有确认收尾" in requested, requested
    refused = tree.stop_all_text([outcome("a", accepted=False)])
    assert "一个都没停成" in refused, refused


def test_the_batch_stop_is_not_a_second_rpc_or_a_second_terminal_state():
    """整批停止复用同一个 `task.cancel` 通道，不新增客户端方法。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    lane = (root / "pet/assistant/harness_lane.py").read_text(encoding="utf-8")
    assert "cancel_all" not in lane and "task.cancelAll" not in lane
    assert "stopAllResolved.connect" in lane, "整批的汇总要能进状态行"
    view = (root / "pet/assistant/task_tree_view.py").read_text(encoding="utf-8")
    assert "_canceller(" in view, "整批走的就是单停那个通道"


def test_the_lane_writes_the_batch_stop_summary_on_the_state_line():
    """整批停止的汇总不只住在面板底那一行：面板一收起，状态行那句还在。"""
    import types

    _qapp()
    from tests.test_assistant_task_tree import _Turn, _fake_panel, _lane, _spawn

    tree = _tree()
    panel, _body, _layout = _fake_panel()
    lane = _lane(panel)
    children = [
        _task_info(taskId="task:7-0001", phase="running",
                   role=_role(), identity={"modelId": "work-model"}),
        _task_info(taskId="task:7-0002", phase="queued",
                   role=_role("reviewer", "审核肥鱼", "reviewer", "review-model")),
    ]
    stopped = []

    class _Client:
        """`task.cancel` 的替身：受理并已收尾（整批汇总那一句据它写成"已停止"）。"""

        def cancel_child(self, identity, task_id, **kwargs):
            stopped.append(task_id)
            return types.SimpleNamespace(
                task_id=task_id, accepted=True, reason="cancel_requested",
                phase="settled", phase_before="running", settled=True,
                drained=True, quiescent=True, processes_still_running=(), note="")

    lane._task_list_rows = lambda _parent_turn: children
    lane.turn = _Turn("turn:t1", "id1")
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: _Client())
    lane._sync_task_tree(types.SimpleNamespace(tools=(_spawn(),), turn_id="turn:t1"))
    block = lane._task_tree
    assert block is not None and block.header_title() == "鱼群", block.header_title()
    block.header.click()
    block.stop_all_button.click()
    block.stop_all_button.click()
    _wait(lambda: panel.states)
    assert stopped == ["task:7-0001", "task:7-0002"], (
        "整批走的仍是那条单停通道，每条 child 一次 `task.cancel`", stopped)
    text, kwargs = panel.states[-1]
    assert "已停止全部 2 个子任务" in text, text
    assert kwargs.get("kind") == "done"
    lane.turn = None


def test_a_detached_fish_row_survives_the_turn_and_keeps_following_its_original_parent():
    """回合结束后，坞里那只后台肥鱼还在，并且还跟着**原父回合**的真实状态走。

    `task.list` 是按父回合核对所有权的（`-32042 not_your_child`），所以新回合的身份读不到
    老回合的 child：留着自己的那份原父身份，行才不会既消失、又停在"在跑"。
    """
    import types

    from tests.test_assistant_task_tree import _OwnedClient, _Turn, _fake_panel, _lane, _spawn

    _qapp()
    panel, _body, _layout = _fake_panel()
    lane = _lane(panel)
    owners = {"turn:t1": "id1", "turn:t2": "id2"}
    client = _OwnedClient(
        {"turn:t1": [_fish_info("task:7-0001", detached=True)], "turn:t2": []},
        owners.get)
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: client)
    # 列表读取现在是后台的（帧里不再有同步 RPC）。这条用例要观察"每一帧都真的换了答案"，
    # 把合并窗收紧到 0：帧一来就允许再问一次（与修前每帧同步读的观测口径一致）。
    lane._task_read_interval = 0.0

    lane.turn = _Turn("turn:t1", "id1")
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(_spawn(),), turn_id="turn:t1", is_terminal=False))
    assert _wait(lambda: "turn:t1" in lane._task_lists and not lane._task_read_busy)
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(_spawn(),), turn_id="turn:t1", is_terminal=True))
    assert _wait(lambda: not lane._task_read_busy)

    lane.turn = _Turn("turn:t2", "id2")
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(), turn_id="turn:t2", is_terminal=False))
    assert _wait(lambda: not lane._task_read_busy)

    block = lane._task_tree
    assert block is not None, "后台肥鱼跨回合后整块被收起了"
    assert [row.task_id for row in block.rows()] == ["task:7-0001"], block.rows()
    row = block.rows()[0]
    assert row.detached and row.status == "running", (row.detached, row.status)
    assert block.header_title() == "鱼群", block.header_title()
    assert "1 个在跑" in block.header_meta(), block.header_meta()

    # 引擎那边它收尾了：原父回合那份列表会把这个结局带回来。
    client.children["turn:t1"] = [_fish_info(
        "task:7-0001", phase="settled", detached=True,
        result={"status": "committed", "resultRevision": 7})]
    lane._sync_task_tree(types.SimpleNamespace(
        tools=(), turn_id="turn:t2", is_terminal=False))
    assert _wait(lambda: {item.task_id: item.status
                          for item in lane._task_tree.rows()}.get("task:7-0001")
                 == "committed"), [item.status for item in lane._task_tree.rows()]
    settled = {item.task_id: item for item in lane._task_tree.rows()}["task:7-0001"]
    assert settled.status == "committed", settled.status
    assert any(turn_id == "turn:t1" for _identity, turn_id in client.lists), client.lists
    assert panel is not None
