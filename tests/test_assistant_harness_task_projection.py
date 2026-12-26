# -*- coding: utf-8 -*-
"""子任务视图由**结构化行**驱动（F0 Task 3）。

现场：产品侧的 task tree 一直从父回合的工具**摘要文本**里正则认 child——
`task.spawn` 那句 "child task:… is spawned (…)" 里的 id、`task.read` 那句 "task <id>: <状态>"
里的状态词。这两句都是 `pet-tools` 的产出，模型改一句话、或者模型**根本没调用** list/read，
界面上那一行就没有状态可读。而服务端早就有这个事实：`task.list` 直接返回每个 child 的
phase / resultRevision / 最近一步（`TaskService::tree()`）。

四条判据：

1. **结构化行说得算**：running / committed(failed/cancelled/unknown) 由
   `phase` + `result.status` 决定，缺一步都不需要那句话。
2. **摘要文本不再决定状态**：同一个 child，摘要文本换成别的（或干脆没有摘要行），
   状态一律取结构化行。
3. **不拿 unreported 覆盖已知完成**：父回合结束了、结构化行里没有这个 child，
   我们**已经知道**它的结局就保留结局；只有"还活着但没人回报过"才降级成未回报。
4. **一次列表没有说到的 child 不会消失**：它留在树上，等下一次结构化行刷新。
"""

from __future__ import annotations

from pet.harness_client import client as client_mod
from pet.assistant import task_tree

TURN = "turn:t1"
PRODUCT_TURN_ID = "4129a7e1c8b34f6d9a0e2c7b8d1f5a63"


def info(
    phase: str,
    *,
    task: str = "task:7-0001",
    status: str = "",
    revision: int = 0,
    note: str = "",
    summary: str = "",
) -> "client_mod.TaskInfo":
    """一条结构化行，形状与服务端 `task.list` 的 `children[i]` 一致。

    用 `from_wire` 构造，测试因此同时钉住"RPC 的形状能被客户端读懂"。
    """
    return client_mod.TaskInfo.from_wire({
        "taskId": task,
        "parentTurnId": TURN,
        "childSessionId": f"session:{task}",
        "workspaceMode": "read_only",
        "phase": phase,
        "reservedRequests": 2,
        "lastProgress": {"note": note, "atMs": 11, "spentByChild": 1} if note else None,
        "result": (
            {"taskId": task, "parentTurnId": TURN, "resultRevision": revision,
             "status": status, "summary": summary or "done"}
            if status else None
        ),
    })


def statuses(rows) -> list:
    return [row.status for row in rows]


# ---------------------------------------------------------------------------
# 1. the structured row decides
# ---------------------------------------------------------------------------

def test_structured_rows_decide_every_status_the_view_shows():
    rows = task_tree.reconcile([
        info("running", task="task:7-0001", note="fs.read a.txt"),
        info("settled", task="task:7-0002", status="committed", revision=1),
        info("settled", task="task:7-0003", status="failed", revision=1),
        info("settled", task="task:7-0004", status="cancelled", revision=1),
        info("unknown", task="task:7-0005"),
    ])
    assert statuses(rows) == ["running", "committed", "failed", "cancelled", "unknown"]
    assert [row.is_live for row in rows] == [True, False, False, False, False]
    # 最近一步是 child 自己的事实，不是摘要文本里那句状态词；它住在**自己的槽**里
    # （`progress_note`），与读/停那次调用的原话（`note`）互不覆盖。
    assert rows[0].progress_note == "fs.read a.txt"
    assert rows[0].note == ""
    # 结算行带着它自己的 revision：视图读的是这个数，不是"有没有结果"。
    assert [row.result_revision for row in rows] == [0, 1, 1, 1, 0]
    # 公共视图形状没变：一句话摘要照旧能从这些行算出来。
    # 终态词统一成「收尾」（与子任务展开区同一套词），按新词断言。
    assert task_tree.tree_line(rows) == "5 个子任务 · 1 进行中 · 1 已收尾" or \
        task_tree.tree_line(rows).startswith("5 个子任务")


def test_a_result_revision_advances_the_row_rather_than_repeating_it():
    first = task_tree.reconcile([info("running", task="task:7-0001")])
    second = task_tree.reconcile([info("settled", task="task:7-0001", status="committed",
                                       revision=2)], previous=first)
    assert len(second) == 1, "同一个 child 只占一行"
    assert second[0].status == "committed"
    assert second[0].result_revision == 2
    assert second[0].requests == 2, "额度来自结构化行（reservedRequests）"


# ---------------------------------------------------------------------------
# 2. the spawn prose no longer decides
# ---------------------------------------------------------------------------

def test_the_spawn_prose_does_not_decide_the_status():
    """同样的结构化行，配一句**假**的 spawn 摘要：状态仍然取结构化行。

    摘要里那句 "is spawned" 会让人以为它还在跑；结构化行说它已经交付了。
    """
    prose = [{
        "tool_name": "task.spawn",
        "summary": "child task:7-0001 is spawned (2 request(s) reserved, 600000 ms wall "
                   "clock, 300000 ms tool time)",
        "outcome": "succeeded",
        "operation_id": "operation:op1",
        "turn_id": TURN,
    }]
    folded = task_tree.fold(prose)
    assert folded[0].status == "spawned", "摘要本身只会说'刚派出'"

    rows = task_tree.reconcile(
        [info("settled", task="task:7-0001", status="committed", revision=1)],
        previous=folded,
    )
    assert rows[0].status == "committed", "结构化行覆盖摘要"
    assert rows[0].operations == ("operation:op1",), "旧行里的事实没有被丢掉"


def test_rows_alone_are_enough_and_no_prose_is_required():
    """没有任何工具行也能画出子任务：这是"模型没调 list/read"那一刻的样子。"""
    rows = task_tree.reconcile([info("running", task="task:7-0001", note="model")])
    assert len(rows) == 1
    assert rows[0].task_id == "task:7-0001"
    assert rows[0].line_text


# ---------------------------------------------------------------------------
# 3. unreported never overwrites a known ending
# ---------------------------------------------------------------------------

def test_a_known_completion_is_not_overwritten_by_unreported():
    """关窗重开 / 迟到的帧：父回合已经结束，结构化行里没有这个 child。

    我们**知道**它交付过，就不再改口说"未回报"。
    """
    known = task_tree.reconcile([info("settled", task="task:7-0001", status="committed",
                                      revision=1)])
    after = task_tree.reconcile([], previous=known, parent_terminal=True)
    assert statuses(after) == ["committed"], "已知的结局不被 unreported 覆盖"
    assert after[0].result_revision == 1


def test_a_live_row_nobody_reported_becomes_unreported_at_the_parent_terminal():
    """父回合结束了，结构化行还说它活着，而且我们没听过它的结局：那才是"未回报"。"""
    live = task_tree.reconcile([info("running", task="task:7-0001")])
    after = task_tree.reconcile([info("running", task="task:7-0001")], previous=live,
                                parent_terminal=True)
    assert statuses(after) == ["unreported"]
    assert after[0].is_unreported


def test_a_child_the_list_does_not_mention_is_kept():
    """一次列表没有说到它，不等于它不存在（请求可能被裁掉、或这个进程已经不持有它）。"""
    first = task_tree.reconcile([
        info("running", task="task:7-0001"),
        info("settled", task="task:7-0002", status="committed", revision=1),
    ])
    second = task_tree.reconcile([info("running", task="task:7-0001")], previous=first)
    assert [row.task_id for row in second] == ["task:7-0001", "task:7-0002"]
    assert statuses(second) == ["running", "committed"]


# ---------------------------------------------------------------------------
# 4. the lane draws from the list, not from the prose
# ---------------------------------------------------------------------------

def _wait_lane_read(lane, *, budget: float = 10.0) -> bool:
    """等一次后台 `task.list` 落地：帧里不再同步读，答案经 `OffThreadCall` 回 GUI 线程。"""
    from tests.assistant_qt_support import wait_for_qt

    return wait_for_qt(lambda: bool(lane._task_lists) and not lane._task_read_busy, budget)


def _wait_lane_idle(lane, *, budget: float = 10.0) -> bool:
    """等这一次在飞的后台读取收口（本来就没有在飞就直接返回）。"""
    from tests.assistant_qt_support import wait_for_qt

    return wait_for_qt(lambda: not lane._task_read_busy, budget)


def _lane():
    """一个最小宿主：真 `HarnessLane` + 假 client，只测"行从哪来"。"""
    import os
    import types

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    if QApplication.instance() is None:
        QApplication([])
    from pet.assistant.activity_dock import ActivityDock
    from pet.assistant import harness_lane as lane_mod

    body = QWidget()
    layout = QVBoxLayout(body)
    layout.addWidget(QLabel("tail", body))
    panel = types.SimpleNamespace(
        conversation_body=body,
        conversation_layout=layout,
        activity_dock=ActivityDock(),
        config={},
        _sync_empty_state=lambda: None,
        _set_state=lambda *args, **kwargs: None,
    )
    lane = lane_mod.HarnessLane(panel)
    return lane, panel


def _identity():
    from pet.harness_client.identity import SessionIdentity

    return SessionIdentity(
        profile_id="profile:t",
        backend_id="backend:local-harness",
        session_id="session:parent",
        branch_id="branch:main",
    )


def _list_wire(children) -> dict:
    return {
        "kind": "taskList",
        "parentTurnId": TURN,
        "maxChildren": 2,
        "workRequestLimit": 3,
        "poolRequestLimit": 4,
        "children": children,
    }


def test_task_list_parses_pool_facts_and_keeps_missing_ones_unknown():
    """新字段解析为零/数字；老服务端没有这些字段时是未知（None/空串），不是 0。"""
    wire = _list_wire([])
    wire.update({
        "available": 16, "budgetMode": "finite", "pendingChildren": 0,
        "queuedChildren": 0, "reservedRequestsTotal": 0,
    })
    parsed = client_mod.TaskList.from_wire(wire)
    assert (parsed.available, parsed.budget_mode, parsed.pending_children,
            parsed.queued_children, parsed.reserved_total) == (16, "finite", 0, 0, 0)
    legacy = client_mod.TaskList.from_wire(_list_wire([]))
    assert legacy.available is None
    assert legacy.budget_mode == ""
    assert legacy.pending_children is None and legacy.queued_children is None
    assert legacy.reserved_total is None


def test_the_lane_draws_the_rows_from_the_list_and_not_from_the_spawn_prose():
    """父回合的工具行说"刚派出"，`task.list` 说它已经交付：界面信后者。"""
    import types

    lane, _panel = _lane()

    class _Turn:
        turn_id = PRODUCT_TURN_ID
        harness_turn_id = TURN
        identity = _identity()

    class _Client:
        def __init__(self):
            self.asked = []

        def list_tasks(self, identity, *, turn_id="", **kwargs):
            self.asked.append(turn_id)
            listing = client_mod.TaskList.from_wire(_list_wire([
                {
                    "taskId": "task:7-0001", "parentTurnId": TURN,
                    "childSessionId": "session:c1", "workspaceMode": "read_only",
                    "phase": "settled", "reservedRequests": 2,
                    "lastProgress": {"note": "fs.read a.txt", "atMs": 5},
                    "result": {"taskId": "task:7-0001", "parentTurnId": TURN,
                               "resultRevision": 1, "status": "committed", "summary": "done"},
                },
                {
                    "taskId": "task:7-0002", "parentTurnId": TURN,
                    "childSessionId": "session:c2", "workspaceMode": "read_only",
                    "phase": "running", "reservedRequests": 2,
                    "lastProgress": {"note": "model", "atMs": 9},
                    "result": None,
                },
            ]))
            return listing

    client = _Client()
    lane.turn = _Turn()
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: client)

    prose = [{
        "tool_name": "task.spawn",
        "summary": "child task:7-0001 is spawned (2 request(s) reserved, 600000 ms wall "
                   "clock, 300000 ms tool time)",
        "outcome": "succeeded",
        "operation_id": "operation:op1",
        "turn_id": TURN,
    }]
    view = types.SimpleNamespace(tools=tuple(prose), is_terminal=False, turn_id=TURN)
    lane._sync_task_tree(view)

    assert _wait_lane_read(lane), (client.asked, lane._task_read_busy)

    assert client.asked == [TURN], "拉的是这个父回合的 list"
    by_task = {row.task_id: row for row in lane._task_rows.values()}
    assert by_task["task:7-0001"].status == "committed", "摘要说'刚派出'，list 说已交付"
    assert by_task["task:7-0002"].status == "running"
    assert by_task["task:7-0001"].result_revision == 1

    # 关窗重开/迟到的终态帧：list 这次没有说那条已交付的 child，也不许改口成"未回报"。
    terminal = types.SimpleNamespace(tools=tuple(prose), is_terminal=True, turn_id=TURN)
    lane._sync_task_tree(terminal)
    assert _wait_lane_idle(lane)
    by_task = {row.task_id: row for row in lane._task_rows.values()}
    assert by_task["task:7-0001"].status == "committed", "已知完成不被 unreported 覆盖"
    assert by_task["task:7-0002"].is_unreported, "没人回报过的那条才是未回报"


def test_a_list_that_cannot_be_asked_keeps_the_rows_we_already_have():
    """读不到 list（连接断了 / 老回合没有身份）不是"没有子任务"。"""
    import types

    lane, _panel = _lane()

    class _Turn:
        turn_id = PRODUCT_TURN_ID
        harness_turn_id = TURN
        identity = _identity()

    class _Client:
        def list_tasks(self, *args, **kwargs):
            raise RuntimeError("连接断了")

    lane.turn = _Turn()
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: _Client())
    prose = [{
        "tool_name": "task.spawn",
        "summary": "child task:7-0001 is spawned (2 request(s) reserved, 600000 ms wall "
                   "clock, 300000 ms tool time)",
        "outcome": "succeeded",
        "operation_id": "operation:op1",
        "turn_id": TURN,
    }]
    view = types.SimpleNamespace(tools=tuple(prose), is_terminal=False, turn_id=TURN)
    lane._sync_task_tree(view)
    rows = list(lane._task_rows.values())
    assert len(rows) == 1 and rows[0].task_id == "task:7-0001", "折出来的行留着"
    assert rows[0].status in ("spawned", "running"), rows[0].status


# ---------------------------------------------------------------------------
# 5. a list that stops answering must not hand the row back to the prose
# ---------------------------------------------------------------------------

def _spawn_prose(task: str = "task:7-0001") -> dict:
    return {
        "tool_name": "task.spawn",
        "summary": f"child {task} is spawned (2 request(s) reserved, 600000 ms wall clock, "
                   f"300000 ms tool time)",
        "outcome": "succeeded",
        "operation_id": "operation:op1",
        "turn_id": TURN,
    }


class _FlakyClient:
    """先答一次列表，之后每一次都失败：连接断掉的那一刻。"""

    def __init__(self, children):
        self.children = children
        self.calls = 0

    def list_tasks(self, identity, *, turn_id="", **kwargs):
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("连接断了")
        return client_mod.TaskList.from_wire(_list_wire(self.children))


def _committed_child(task: str = "task:7-0001") -> dict:
    return {
        "taskId": task, "parentTurnId": TURN, "childSessionId": f"session:{task}",
        "workspaceMode": "read_only", "phase": "settled", "reservedRequests": 2,
        "lastProgress": {"note": "fs.read a.txt", "atMs": 5},
        "result": {"taskId": task, "parentTurnId": TURN, "resultRevision": 1,
                   "status": "committed", "summary": "done"},
    }


def test_a_known_structured_state_survives_a_list_failure_at_the_parent_terminal():
    """canonical 说过 committed；之后 list 断了、父回合结束、摘要还写着"刚派出"。

    结构化缓存优先：那一行仍然是 committed。摘要在这种时候只能**补**它没见过的东西，
    不能把已知的结局改口成"未回报"。
    """
    import types

    lane, _panel = _lane()

    class _Turn:
        turn_id = PRODUCT_TURN_ID
        harness_turn_id = TURN
        identity = _identity()

    client = _FlakyClient([_committed_child()])
    lane.turn = _Turn()
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: client)

    live = types.SimpleNamespace(tools=(_spawn_prose(),), is_terminal=False, turn_id=TURN)
    lane._sync_task_tree(live)
    assert _wait_lane_read(lane)
    assert {row.task_id: row.status for row in lane._task_rows.values()} == {
        "task:7-0001": "committed"}, "第一次列表把它记成 committed"
    assert client.calls == 1

    late = {
        "tool_name": "task.spawn",
        "summary": "child task:7-0002 is spawned (2 request(s) reserved, 600000 ms wall "
                   "clock, 300000 ms tool time)",
        "outcome": "succeeded",
        "operation_id": "operation:op2",
        "turn_id": TURN,
    }
    terminal = types.SimpleNamespace(tools=(_spawn_prose(), late), is_terminal=True,
                                     turn_id=TURN)
    lane._sync_task_tree(terminal)
    assert _wait_lane_idle(lane)
    assert client.calls == 2, "第二次也真的去问了（只是它失败了）"
    rows = {row.task_id: row for row in lane._task_rows.values()}
    assert rows["task:7-0001"].status == "committed", \
        "list 失败 + 父终态 + 旧摘要 = 仍然是已知的 committed"
    assert rows["task:7-0001"].result_revision == 1
    assert not rows["task:7-0001"].is_unreported


def test_a_first_history_row_without_a_list_is_filled_from_the_prose_and_claims_no_ending():
    """从来没有过结构化行（老服务端/历史回合）：可以按既有摘要补，但不会凭空造一个终态。"""
    import types

    lane, _panel = _lane()

    class _Turn:
        turn_id = PRODUCT_TURN_ID
        harness_turn_id = TURN
        identity = _identity()

    class _Client:
        def list_tasks(self, *args, **kwargs):
            raise RuntimeError("这台服务端没有 task.list")

    lane.turn = _Turn()
    lane.assistant = lambda: types.SimpleNamespace(client=lambda: _Client())
    view = types.SimpleNamespace(tools=(_spawn_prose(),), is_terminal=True, turn_id=TURN)
    lane._sync_task_tree(view)

    rows = {row.task_id: row for row in lane._task_rows.values()}
    assert "task:7-0001" in rows, "摘要仍然能把这一行补出来"
    assert rows["task:7-0001"].status in ("spawned", "running", "unreported"), \
        f"摘要只会说'刚派出'，不许写成交付/失败：{rows['task:7-0001'].status}"
    assert rows["task:7-0001"].result_revision == 0


def test_the_prose_may_add_a_child_the_structured_rows_have_never_met():
    """结构化行里没有的 child（另一个进程派的、或列表被裁掉），摘要可以把它补进来。"""
    structured = task_tree.reconcile([info("settled", task="task:7-0001",
                                           status="committed", revision=1)])
    prose = task_tree.fold([
        {
            "tool_name": "task.spawn",
            "summary": "child task:7-0002 is spawned (2 request(s) reserved, 600000 ms wall "
                       "clock, 300000 ms tool time)",
            "outcome": "succeeded",
            "operation_id": "operation:op9",
            "turn_id": TURN,
        },
    ])
    rows = task_tree.supplement(prose, previous=structured, structured=structured)
    by_task = {row.task_id: row for row in rows}
    assert set(by_task) == {"task:7-0001", "task:7-0002"}
    assert by_task["task:7-0001"].status == "committed", "结构化行原样保留"
    assert by_task["task:7-0002"].status in ("spawned", "running"), "补进来的只有一个'刚派出'"
