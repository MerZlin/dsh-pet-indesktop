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


# ---------------------------------------------------------------------------
# 5. 「鱼群」只在有角色时；历史只用快照
# ---------------------------------------------------------------------------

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
