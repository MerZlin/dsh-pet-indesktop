import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

from pet.assistant import goal_page, harness_session
from tests.test_assistant_harness_sessions import (
    _FakeService, _config, _pump, _release, asst_panel,
)
from tests.test_harness_client_support import harness_binary, isolated, write_script

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")
OBJECTIVE = "验证自动续作"


def _answer(text):
    return {"text": text, "finishReason": "stop"}


def _tool(name, **arguments):
    return {"toolCalls": [{"name": name, "arguments": arguments}], "finishReason": "tool_use"}


def _artifact(id_, path):
    return {"id": id_, "statement": id_, "required": True, "kind": "artifact",
            "independence": "machine", "evidence": {"path": path, "expect": {"exists": True}}}


def _manual(id_="manual-result", statement="由我核对结果"):
    return {"id": id_, "statement": statement, "required": True, "kind": "manual",
            "evidence": {}, "independence": "user_attested"}


def _model_goal(basis, *, criteria=None):
    return _tool("goal.create", objective=OBJECTIVE, basis=basis,
                 criteria=list(criteria or [_manual()]))


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    def build(script, **options):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        options.setdefault("assistant_harness_approval", "ask")
        config = _config(tmp_path / "config-root", workspace=workspace,
                         script=write_script(tmp_path, script), **options)
        # 身份只从生产装配的那一个接缝给：脚本路径上 `HarnessAssistant` 自己会追加一次
        # `workspace_identity_args(...)`，再从 `extra_args` 塞一段就是重复 flag。
        monkeypatch.setattr(
            harness_session,
            "workspace_identity_args",
            lambda config, workspace=None, root=None: (
                "--workspace-id", "workspace:goal-e2e"),
        )
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        panel.show()
        return panel, panel._harness_lane, config

    from pet.config import _default_agent_write_root_cached

    _default_agent_write_root_cached.cache_clear()
    with isolated(tmp_path):
        panels = []

        def open_panel(*args, **kwargs):
            result = build(*args, **kwargs)
            panels.append(result[0])
            return result

        yield open_panel
        from shiboken6 import isValid

        for panel in panels:
            if isValid(panel):
                _release(panel)
    _default_agent_write_root_cached.cache_clear()


def _send(panel, text):
    panel.set_input_text(text)
    panel.send_message()


def _published_model_texts(client) -> str:
    """harness 事件库已发布的模型回复/工具调用文本（落库事实，不随 last_view 被下一回合冲掉）。"""
    import json
    import sqlite3
    from contextlib import closing

    from pet.assistant.memory_turn_refs import open_readonly

    facts = getattr(getattr(client, "hello", None), "instance_facts", None)
    root = str(getattr(facts, "store_root", "") or "")
    if not root:
        return ""
    db, _problem = open_readonly(root)
    if db is None:
        return ""
    try:
        with closing(db):
            rows = db.execute(
                "SELECT envelope FROM events WHERE category = 'model_message' "
                "AND published_at IS NOT NULL AND json_valid(envelope)"
            ).fetchall()
        chunks = []
        for (raw,) in rows:
            try:
                envelope = json.loads(raw)
            except (TypeError, ValueError):
                continue
            payload = envelope.get("payload") if isinstance(envelope, dict) else None
            if isinstance(payload, dict):
                chunks.append(json.dumps(payload, ensure_ascii=False))
        return "\n".join(chunks)
    except sqlite3.Error:
        return ""


def _labels(panel):
    return [label.text() for label in panel.goal_conversation_card.findChildren(QLabel)
            if label.isVisible()]


def _button(panel, text):
    return next((b for b in panel.goal_conversation_card.findChildren(QPushButton)
                 if b.isVisible() and b.isEnabled() and b.text() == text), None)


def _create_goal(panel, lane, *, limit, extra_criteria=()):
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and not panel._busy, 15)
    client = lane.assistant().client()
    criteria = [_artifact("still-missing", "missing.txt"), *extra_criteria]
    goal = client.call("goal.create", {
        "objective": OBJECTIVE, "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": "create", "acceptance": {"mode": "all", "criteria": criteria},
        "budget": {"maxContinuations": limit},
    })
    assert goal["accepted"], goal
    panel.goal_conversation_card.refresh()
    assert _pump(lambda: _button(panel, "展开判据"), 10)
    _button(panel, "展开判据").click()
    return client, goal["goalId"]


def _manual_start(panel, lane, *, limit=25, extra_criteria=()):
    client, goal_id = _create_goal(panel, lane, limit=limit, extra_criteria=extra_criteria)
    _button(panel, "继续").click()
    assert lane.turn is not None, panel.state_text()
    return client, goal_id


def _read(client, goal_id):
    return client.call("goal.read", {"goalId": goal_id})


def _goal(client, budget=20):
    found = []

    def ready():
        if not found:
            found.extend(client.call("goal.list", {})["goals"])
        return bool(found)

    assert _pump(ready, budget), "模型建的目标没有出现在列表里"
    return found[0]


def _decision_done(panel, budget=20):
    """等到自动续作这一次判定真正走完（绑定读、目标读都没有在手）。"""
    controller = panel.goal_autocontinue
    return _pump(lambda: controller._discovering is None and controller._pending is None
                 and not controller._discovery_queue and not controller._deferred, budget)


def _count_goal_submissions(monkeypatch):
    attempts = []
    original = harness_session.HarnessTurn.submit

    def capture(turn):
        submission = getattr(turn, "submission", None)
        payload = getattr(submission, "payload", None) or {}
        if payload.get("goalContinuation"):
            attempts.append(payload["goalContinuation"]["goalId"])
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "submit", capture)
    return attempts


def test_model_created_goal_starts_the_first_continuation_without_a_click(scenario):
    """普通回合里模型自己 goal.create 之后，这一轮收口就要开始第一轮续作。"""
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"), _answer("已完成这一轮。"),
                               _answer("不应提交")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已完成这一轮。"
                 and not panel._busy, 30), (_labels(panel), panel.state_text())
    client = lane.assistant().client()
    goal = _goal(client)
    assert goal["goalId"].startswith("goal:model-")
    record = _read(client, goal["goalId"])
    assert record["consumedTurns"] == 1
    assert record["budgetSpent"]["continuations"] == 1
    assert record["status"] == "waiting_user"
    assert [bubble.text() for bubble in panel._bubbles if bubble.role == "user"] == ["开始"]


@pytest.mark.parametrize("hide_method", ["hide", "showMinimized"])
def test_the_first_continuation_runs_without_restoring_the_panel(scenario, hide_method):
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               _answer("已完成这一轮。")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.turn is not None, 15)
    getattr(panel, hide_method)()
    assert not panel.isVisible() if hide_method == "hide" else panel.isMinimized()
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 15)
    client = lane.assistant().client()
    goal = _goal(client)
    assert _pump(lambda: lane.last_view.body == "已完成这一轮。" and not panel._busy, 8), (
        panel.state_text(), _read(client, goal["goalId"]))
    record = _read(client, goal["goalId"])
    assert record["consumedTurns"] == 1
    assert record["budgetSpent"]["continuations"] == 1
    assert [bubble.text() for bubble in panel._bubbles if bubble.role == "user"] == ["开始"]
    assert not panel.isVisible() if hide_method == "hide" else panel.isMinimized()


def test_confirmed_close_keeps_only_the_inflight_turn(scenario):
    panel, lane, _ = scenario([_answer("开始"),
                               _tool("user.ask", question="开始核对吗？", defaultAnswer="继续"),
                               _answer("已记下目标"), _answer("重开后续作")],
                              assistant_keep_running_on_close=True)
    client, goal_id = _manual_start(panel, lane, limit=2)
    assert _pump(lambda: lane.pending_question(), 15)
    question = lane.pending_question().prompt.respond_params("继续")
    panel.close_button.click()
    assert panel.close_confirm.is_open()
    panel.close_confirm.confirm_button.click()
    assert not panel.isVisible()
    assert client.respond_question(question).resolved
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 15)
    assert _read(client, goal_id)["budgetSpent"]["continuations"] == 1
    assert panel.goal_autocontinue.parked_state(goal_id) == "重新打开助手后核对目标"
    panel.show()
    assert _pump(lambda: lane.last_view.body == "重开后续作" and not panel._busy, 15)
    assert _read(client, goal_id)["budgetSpent"]["continuations"] == 2


def test_a_paused_model_goal_does_not_start_a_continuation(scenario):
    panel, lane, _ = scenario([_model_goal("开始"),
                               {"text": "已记下目标", "finishReason": "stop", "delayMs": 1200},
                               _answer("不应提交")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    client = lane.assistant().client()
    goal = _goal(client)
    assert lane.turn is not None
    paused = client.call("goal.pause", {"goalId": goal["goalId"], "mutationId": "user-pause",
                                        "expectedRevision": goal["storedRevision"]})
    assert paused["status"] == "paused"
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 30)
    assert _decision_done(panel)
    record = _read(client, goal["goalId"])
    assert record["budgetSpent"]["continuations"] == 0
    assert record["consumedTurns"] == 0
    assert lane.last_view.body == "已记下目标"


def test_hidden_goal_turn_resumes_from_the_engine_record_without_duplicating(
        scenario, monkeypatch):
    panel, lane, _ = scenario([
        _model_goal("开始"),
        _answer("已记下目标"),
        {"text": "自动一", "finishReason": "stop", "delayMs": 600},
        {"text": "已完成这一轮。", "finishReason": "stop", "delayMs": 600},
        _answer("不应提交"),
    ], assistant_harness_approval="allow")
    attempts = _count_goal_submissions(monkeypatch)
    _send(panel, "开始")
    client = lane.assistant().client()
    goal = _goal(client)
    goal_id = goal["goalId"]
    assert _pump(lambda: _read(client, goal_id)["budgetSpent"]["continuations"] == 1, 20)
    panel.hide()
    assert _pump(lambda: _read(client, goal_id)["budgetSpent"]["continuations"] == 2, 8), (
        panel.state_text(), _read(client, goal_id))
    assert not panel.isVisible()
    assert [bubble.text() for bubble in panel._bubbles if bubble.role == "user"] == ["开始"]
    panel.show()
    panel.hide()
    panel.show()
    panel.hide()
    panel.show()
    assert _decision_done(panel)
    assert attempts == [goal_id, goal_id], "窗口重开又提交了一遍续作"
    assert _pump(lambda: lane.last_view.body == "已完成这一轮。" and not panel._busy, 30), (
        lane.last_view.body, getattr(lane.last_view, "terminal_state", ""),
        getattr(lane.last_view, "summary", ""), lane.turn is not None,
        getattr(lane.last_view, "reason_codes", ()),
        getattr(lane.last_view, "summary_detail", "")[:400],
        panel.state_text(), _read(client, goal_id))
    assert _decision_done(panel)
    assert lane.turn is None
    record = _read(client, goal_id)
    assert record["budgetSpent"]["continuations"] == 2
    assert record["status"] == "waiting_user"
    assert attempts == [goal_id, goal_id]


def test_a_replayed_terminal_does_not_start_a_second_continuation(scenario, monkeypatch):
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               {"text": "已完成这一轮。", "finishReason": "stop",
                                "delayMs": 1500},
                               _answer("不应提交")],
                              assistant_harness_approval="allow")
    attempts = _count_goal_submissions(monkeypatch)
    old = []
    notify = panel._notify_harness_terminal

    def observe(view):
        notify(view)
        if view.body == "已记下目标":
            old.append(view)

    monkeypatch.setattr(panel, "_notify_harness_terminal", observe)
    _send(panel, "开始")
    client = lane.assistant().client()
    goal = _goal(client)
    assert _pump(lambda: attempts == [goal["goalId"]], 30)
    assert old, "创建目标那一轮的终态没有落地"
    turn = lane.turn
    assert turn is not None, "续作回合没有被受理"
    panel.goal_autocontinue.terminal(lane, old[0])
    assert lane.turn is turn, "重放的旧终态把正在跑的续作回合清掉了"
    assert attempts == [goal["goalId"]]
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已完成这一轮。"
                 and not panel._busy, 30)
    panel.goal_autocontinue.terminal(lane, old[0])
    assert _decision_done(panel)
    assert attempts == [goal["goalId"]]
    assert lane.last_view.body == "已完成这一轮。"



def test_a_receipt_without_turn_id_is_unlocked_instead_of_latching(scenario):
    """`duplicateOf` 回执没有 `turnId`：核不准就不猜，解锁并说明，不提交。

    改前（审计 P2）：`turn.harness_turn_id != turn_id` 直接 `return`，`_active` 留在一个
    永远不会再有终态的回合上，`_resume` 之后全部早退——自动续作对这条目标永久失效，
    而卡片只写“未在运行，可继续”。
    """
    panel, lane, _ = scenario([_answer("第一轮"), _answer("第二轮")],
                              assistant_harness_approval="allow")
    _send(panel, "第一轮")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    old = lane.last_view
    _send(panel, "第二轮")
    assert _pump(lambda: lane.last_view is not old and lane.last_view.is_terminal
                 and not panel._busy, 20)
    controller = panel.goal_autocontinue
    ghost = SimpleNamespace(harness_turn_id="", client=lane.assistant().client(),
                            submission=SimpleNamespace(submission_id="submission:" + "b" * 24))
    controller._active = ("goal:ghost", ghost)
    controller.terminal(lane, old)
    assert controller._active is None, "回执没有 turnId 时把控制器永久闩住了"
    state = controller.status("goal:ghost")
    assert state is not None and "回合身份" in state[1], state
    assert lane.last_view is not old, "旧终态不该被当成新回合重放"


def test_a_receipt_without_turn_id_is_adopted_when_the_lane_just_finished_it(scenario, monkeypatch):
    """lane 刚收口的就是这一帧：认下来（不闩、也不重复提交）。"""
    panel, lane, _ = scenario([_answer("开始"), _answer("不应提交")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    attempts = _count_goal_submissions(monkeypatch)
    controller = panel.goal_autocontinue
    ghost = SimpleNamespace(harness_turn_id="", client=lane.assistant().client(),
                            submission=SimpleNamespace(submission_id="submission:" + "b" * 24))
    controller._active = ("goal:ghost", ghost)
    controller.terminal(lane, lane.last_view)
    assert controller._active is None, "认下来的那一轮仍然把控制器闩住了"
    assert _pump(lambda: controller._pending is None and controller._discovering is None, 10)
    assert attempts == [], "认下来的那一轮不该凭空提交续作"


def test_two_waiting_goals_keep_separate_decisions_and_cancel_one_by_one(scenario):
    """两条目标同时等这一轮结束：各留一条、谁也不许覆盖；取消只取消那一条。

    改前是"只有一个槽"：第二条要等时第一条被顶掉（或者反过来），而且是静默的。
    """
    panel, lane, _ = scenario([_answer("开始")], assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    controller._defer("goal:a", "turn:a-1", 0)
    controller._defer("goal:b", "turn:b-1", 3)
    assert set(controller._deferred) == {"goal:a", "goal:b"}
    assert controller._deferred["goal:a"] == ("turn:a-1", 0, lane.composer_owner())
    assert controller._deferred["goal:b"] == ("turn:b-1", 3, lane.composer_owner())
    assert controller.status("goal:a")[0] and controller.status("goal:b")[0]
    controller.stop_goal("goal:b")
    assert set(controller._deferred) == {"goal:a"}, "取消一条把另一条也带走了"
    assert controller.status("goal:b")[1], "取消那一条没有留下原因"
    assert controller.status("goal:a")[0], "另一条不该被一起清掉"
    controller.user_stop()
    assert not controller._deferred
    assert controller.status("goal:a")[1], "总停之后那条等待没有留下原因"


def test_waiting_decisions_are_bounded_and_deduped_by_goal(scenario):
    """等待决定按 goalId 去重、总量有界（与 `_seen` 同一个界）。"""
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("开始")], assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    for index in range(autocontinue._DEFERRED_GOALS + 8):
        controller._defer(f"goal:w{index:02d}", f"turn:w{index:02d}-1", 0)
    assert len(controller._deferred) == autocontinue._DEFERRED_GOALS
    assert controller._deferred["goal:w00"] == ("turn:w00-1", 0, lane.composer_owner())
    assert "队列已满" in controller.parked_state(f"goal:w{autocontinue._DEFERRED_GOALS:02d}")
    controller._defer("goal:w07", "turn:w07-2", 5)
    assert controller._deferred["goal:w07"] == ("turn:w07-2", 5, lane.composer_owner())
    assert len(controller._deferred) == autocontinue._DEFERRED_GOALS, "同一个目标又占了一格"


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
def test_a_binding_read_failure_is_visible_and_retried(scenario, monkeypatch):
    """绑定读不出来：问题行上看得见，下一真实事件（重新可见）安全重试一次。"""
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               _answer("自动续作"), _answer("不应提交")],
                              assistant_harness_approval="allow")
    real = autocontinue.goals_bound_to_turn
    calls = []

    def flaky(root, turn_id, *, workspace_id):
        calls.append(turn_id)
        if len(calls) == 1:
            raise RuntimeError("store 读不出来")
        return real(root, turn_id, workspace_id=workspace_id)

    monkeypatch.setattr(autocontinue, "goals_bound_to_turn", flaky)
    _send(panel, "开始")
    assert _pump(lambda: autocontinue.PROBLEM_BINDING in getattr(panel, "_problems", {}), 20), (
        getattr(panel, "_problems", {}), panel.state_text())
    client = lane.assistant().client()
    goal = _goal(client)
    assert _read(client, goal["goalId"])["budgetSpent"]["continuations"] == 0
    panel.hide()
    panel.show()
    assert _pump(lambda: '"自动续作"' in _published_model_texts(client)
                 and autocontinue.PROBLEM_BINDING not in getattr(panel, "_problems", {}), 30), (
        _labels(panel), panel.state_text())
    assert len(calls) >= 2, calls
    assert autocontinue.PROBLEM_BINDING not in getattr(panel, "_problems", {})


def test_an_unbounded_goal_shows_unlimited_and_is_not_blocked(scenario):
    """没有显式上限：进度写「不限」，照旧自动续作，不摆加预算动作。"""
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               _answer("已完成这一轮。")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已完成这一轮。"
                 and not panel._busy, 30), (_labels(panel), panel.state_text())
    client = lane.assistant().client()
    goal = _goal(client)
    record = _read(client, goal["goalId"])
    assert record["budget"]["maxContinuations"] == goal_page.UNBOUNDED
    assert record["budget"]["maxWorkRequests"] == goal_page.UNBOUNDED
    assert record["budget"]["maxActiveMs"] == goal_page.UNBOUNDED
    assert _pump(lambda: any("续作 1/不限" in text and "请求 1/不限" in text
                             for text in _labels(panel)), 10), _labels(panel)
    assert not any(button.text() == "加预算并继续"
                   for button in panel.goal_conversation_card.findChildren(QPushButton))


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
def test_exhausted_explicit_budget_can_be_raised_in_place(scenario, monkeypatch):
    """显式上限用完：卡片给「加预算并继续」，同一个目标原地恢复、证据不丢。"""
    panel, lane, _ = scenario([_answer("开始"), _answer("手动轮"), _answer("自动一"),
                               _answer("自动二")],
                              assistant_harness_approval="allow")
    attempts = _count_goal_submissions(monkeypatch)
    client, goal_id = _manual_start(panel, lane, limit=1)
    assert _pump(lambda: "达到续作上限" in _labels(panel), 20), _labels(panel)
    before = _read(client, goal_id)
    assert before["budget"]["maxContinuations"] == 1, before
    assert before["budgetSpent"]["continuations"] == 1, before
    assert before["status"] in {"active", "paused"}, before
    card = panel.goal_conversation_card
    assert _pump(lambda: any(edit.isVisible() for edit in
                             card.findChildren(QLineEdit, "assistant-goal-budget-add")), 20)
    assert not any(button.isVisible() and button.text() == "继续"
                   for button in card.findChildren(QPushButton)), "上限用完时不该再给必然被拒的「继续」"
    editor = next(edit for edit in card.findChildren(QLineEdit, "assistant-goal-budget-add")
                  if edit.isVisible())
    assert editor.text() == "", "加预算输入框不许预填一个默认点数"
    editor.setText("2")
    button = next(b for b in card.findChildren(QPushButton) if b.text() == "加预算并继续")
    assert _pump(lambda: button.isEnabled(), 5)
    button.click()
    assert _pump(lambda: '"自动一"' in _published_model_texts(client), 30), (
        _labels(panel), _read(client, goal_id))
    raised = _read(client, goal_id)
    assert raised["goalId"] == goal_id
    assert raised["budget"]["maxContinuations"] == 3
    assert raised["acceptance"]["criteria"][0]["id"] == "still-missing"
    assert [goal["goalId"] for goal in client.call("goal.list", {})["goals"]] == [goal_id]
    assert _pump(lambda: _read(client, goal_id)["budgetSpent"]["continuations"] == 3
                 and _read(client, goal_id)["status"] == "paused", 40), _read(client, goal_id)
    assert _pump(lambda: lane.turn is None and not panel._busy, 20)
    final = _read(client, goal_id)
    assert final["consumedTurns"] == 3
    assert final["acceptance"]["criteria"][0]["id"] == "still-missing"
    assert attempts == [goal_id, goal_id, goal_id]


def test_plain_user_text_about_budget_changes_nothing(scenario, monkeypatch):
    """用户随口说「再加 100 轮预算」不是手势：不发 goal.resume、不改上限。"""
    resume_calls = []
    original = goal_page.GoalPage.resume

    def record_resume(self, goal_id, revision, **kwargs):
        resume_calls.append((goal_id, revision, kwargs))
        return original(self, goal_id, revision, **kwargs)

    monkeypatch.setattr(goal_page.GoalPage, "resume", record_resume)
    panel, lane, _ = scenario([_model_goal("开始"), _answer("已记下目标"),
                               _answer("已完成这一轮。"), _answer("收到了。")],
                              assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已完成这一轮。"
                 and not panel._busy, 30), (_labels(panel), panel.state_text())
    client = lane.assistant().client()
    goal = _goal(client)
    before = _read(client, goal["goalId"])["budget"]
    _send(panel, "再加 100 轮预算")
    assert _pump(lambda: lane.last_view and lane.last_view.body == "收到了。"
                 and not panel._busy, 30), (_labels(panel), panel.state_text())
    assert _decision_done(panel)
    assert _read(client, goal["goalId"])["budget"] == before
    assert resume_calls == []
    assert [item["goalId"] for item in client.call("goal.list", {})["goals"]] == [goal["goalId"]]
    assert not any(button.text() == "加预算并继续"
                   for button in panel.goal_conversation_card.findChildren(QPushButton))


def test_goal_update_results_bind_only_by_their_own_blob():
    """`goal.update` 不写 basis/lastTurn：绑定只能来自这一次工具结果的 blob。"""
    from pet.assistant.goal_continue import goal_ids_in_tool_results

    class FakeClient:
        def __init__(self):
            self.reads = []

        def read_blob_text(self, digest):
            self.reads.append(digest)
            return {
                "update": '{"goalId":"goal:model-1","status":"active"}',
                "noise": "not json",
            }.get(digest, "{}")

    client = FakeClient()
    assert goal_ids_in_tool_results(client, ["update", "update"]) == ("goal:model-1",)
    assert client.reads == ["update"]
    for digest in ("noise", "missing"):
        with pytest.raises(ValueError):
            goal_ids_in_tool_results(client, [digest])


def test_empty_uncovered_goal_with_prior_attempt_is_stopped_with_visible_reason(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("ordinary turn")], assistant_harness_approval="allow")
    _send(panel, "ordinary turn")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    reply = {
        "goalId": "goal:empty", "objective": "完成季度报告", "status": "active",
        "decision": "continue", "uncovered": [], "consumedTurns": 1,
        "budgetSpent": {"continuations": 1}, "acceptance": {"criteria": [_manual()]},
        "evidence": [{"criterionId": "manual-result", "passed": True}],
    }
    submissions = []
    monkeypatch.setattr(autocontinue, "submit",
                        lambda *args, **kwargs: (submissions.append(args) or True, ""))
    pending = (reply['goalId'], lane, lane.last_view, lane.assistant().client(), 0, "turn:basis")
    controller._advance_one(pending, reply, "")
    assert submissions == []
    assert "没有未覆盖判据" in (controller.status(reply['goalId']) or ('', ''))[1]
    assert reply['consumedTurns'] == 1


def test_new_goal_with_empty_uncovered_still_gets_its_first_turn(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("ordinary turn")], assistant_harness_approval="allow")
    _send(panel, "ordinary turn")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    reply = {
        "goalId": "goal:new", "objective": "完成季度报告", "status": "active",
        "decision": "continue", "uncovered": [], "consumedTurns": 0,
        "budgetSpent": {"continuations": 0}, "acceptance": {"criteria": [_manual()]},
    }
    submissions = []
    monkeypatch.setattr(autocontinue, "submit",
                        lambda *args, **kwargs: (submissions.append(args) or True, ""))
    pending = (reply['goalId'], lane, lane.last_view, lane.assistant().client(), 0, "turn:basis")
    monkeypatch.setattr(controller, "_ready", lambda *_: True)
    controller._advance_one(pending, reply, "")
    assert submissions


def test_completed_turn_with_uncovered_criteria_submits_next_turn(scenario):
    panel, lane, _ = scenario([_answer("开始"), _answer("这一回合的结果"), _answer("自动续作结果")],
                              assistant_goal_max_continuations=0)
    check = {"id": "pass-check", "statement": "命令成功", "required": True, "kind": "check",
             "independence": "machine", "evidence": {"command": [sys.executable, "-c", "pass"],
             "cwd": ".", "expectedExit": 0, "timeoutMs": 10000, "maxOutputBytes": 4096}}
    client, goal = _manual_start(panel, lane, extra_criteria=[check])
    assert _pump(lambda: lane.last_view and lane.last_view.body == "自动续作结果"
                 and not panel._busy, 4), (_labels(panel), _read(client, goal)["status"],
                                            _read(client, goal)["nextAction"])
    assert lane.last_view.terminal_state == "completed"
    assert _read(client, goal)["consumedTurns"] == 2


def test_interrupted_goal_does_not_continue_and_reports_reason(scenario):
    panel, lane, _ = scenario([_answer("开始"), _tool("user.ask", question="等回答", defaultAnswer="继续"),
                              _answer("不应新开回合")])
    client, goal = _manual_start(panel, lane)
    assert _pump(lambda: lane.pending_question(), 10)
    panel.stop_button.click()
    assert _pump(lambda: lane.last_view.terminal_state == "cancelled" and not panel._busy, 10)
    assert _pump(lambda: "目标已中断，不再自动续作。" in _labels(panel), 3)
    assert _read(client, goal)["budgetSpent"]["continuations"] == 1


def test_paused_goal_does_not_continue_after_successful_terminal(scenario):
    panel, lane, _ = scenario([_answer("开始"),
                              _tool("user.ask", question="继续吗", defaultAnswer="继续"),
                              _answer("这轮结束"), _answer("不应提交")])
    client, goal = _manual_start(panel, lane)
    assert _pump(lambda: lane.pending_question(), 10)
    assert client.call("goal.pause", {"goalId": goal, "mutationId": "pause"})["accepted"]
    assert client.respond_question(lane.pending_question().prompt.respond_params("继续")).resolved
    assert _pump(lambda: lane.last_view.body != "开始" and not panel._busy, 10), (
        lane.last_view.body, lane.last_view.terminal_state, panel.state_text())
    assert _pump(lambda: "目标已由你暂停。" in _labels(panel), 3)
    assert _read(client, goal)["budgetSpent"]["continuations"] == 1


def test_failed_continuation_uses_authoritative_decision_before_stopping(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("ordinary turn")], assistant_harness_approval="allow")
    _send(panel, "ordinary turn")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    client, goal_id = _create_goal(panel, lane, limit=25)
    goal = _read(client, goal_id)
    assert goal["status"] == "active"
    assert goal["decision"] == "continue"
    previous_turn = lane.last_view

    failed = SimpleNamespace(
        session_id=lane.last_view.session_id, branch_id=lane.last_view.branch_id,
        terminal_turn_id="turn:failed-goal-continuation",
        turn_id="turn:failed-goal-continuation",
        terminal_state="failed",
        reason_codes=("verification_inconclusive",),
        body="已交付正文",
        quiescence={"executionQuiescent": True, "sideEffectUnknown": False},
        pending_approvals=(),
        is_terminal=True,
    )
    lane.last_view = failed
    lane.turn = None
    active_turn = SimpleNamespace(
        harness_turn_id=failed.turn_id,
        client=client,
        submission=SimpleNamespace(
            submission_id="submission:goal-continuation-000000000000000000000001"),
    )
    controller = panel.goal_autocontinue
    controller._active = (goal_id, active_turn)
    submissions = []
    monkeypatch.setattr(
        autocontinue,
        "submit",
        lambda *args, **kwargs: (submissions.append((args, kwargs)) or (True, "")),
    )
    controller.terminal(lane, failed)
    assert _pump(lambda: controller._pending is None, 10)
    assert submissions, "权威 active/continue 决定未能越过 failed 终态阻挡"


def test_failed_continuation_does_not_override_authoritative_pause(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("ordinary turn")], assistant_harness_approval="allow")
    _send(panel, "ordinary turn")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    client, goal_id = _create_goal(panel, lane, limit=25)
    client.call("goal.pause", {"goalId": goal_id, "mutationId": "test-pause"})

    failed = SimpleNamespace(
        session_id=lane.last_view.session_id, branch_id=lane.last_view.branch_id,
        terminal_turn_id="turn:failed-paused-goal",
        turn_id="turn:failed-paused-goal",
        terminal_state="failed",
        reason_codes=("verification_inconclusive",),
        body="已交付正文",
        quiescence={"executionQuiescent": True, "sideEffectUnknown": False},
        pending_approvals=(),
        is_terminal=True,
    )
    lane.last_view = failed
    lane.turn = None
    active_turn = SimpleNamespace(
        harness_turn_id=failed.turn_id,
        client=client,
        submission=SimpleNamespace(
            submission_id="submission:goal-continuation-000000000000000000000002"),
    )
    controller = panel.goal_autocontinue
    controller._active = (goal_id, active_turn)
    submissions = []
    monkeypatch.setattr(
        autocontinue,
        "submit",
        lambda *args, **kwargs: (submissions.append((args, kwargs)) or (True, "")),
    )
    controller.terminal(lane, failed)
    assert _pump(lambda: controller._pending is None, 10)
    assert not submissions, "failed 终态绕过了权威 paused 状态"


def test_cancelled_continuation_still_stops_without_reading_goal(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue as autocontinue

    panel, lane, _ = scenario([_answer("ordinary turn")], assistant_harness_approval="allow")
    _send(panel, "ordinary turn")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    client, goal_id = _create_goal(panel, lane, limit=25)
    failed = SimpleNamespace(
        session_id=lane.last_view.session_id, branch_id=lane.last_view.branch_id,
        terminal_turn_id="turn:cancelled-goal-continuation",
        turn_id="turn:cancelled-goal-continuation",
        terminal_state="cancelled",
        reason_codes=("user_cancelled",),
        body="",
        quiescence={"executionQuiescent": True, "sideEffectUnknown": False},
        pending_approvals=(),
        is_terminal=True,
    )
    active_turn = SimpleNamespace(
        harness_turn_id=failed.turn_id,
        client=client,
        submission=SimpleNamespace(
            submission_id="submission:goal-continuation-000000000000000000000003"),
    )
    controller = panel.goal_autocontinue
    controller._active = (goal_id, active_turn)
    read_calls = []
    monkeypatch.setattr(autocontinue, "run_action",
                        lambda action, done: (read_calls.append(action()), done(None, None)))
    controller.terminal(lane, failed)
    assert read_calls == []
    assert controller.status(goal_id)[1] == autocontinue._INTERRUPTED


def test_failed_turn_is_not_continued(scenario):
    panel, lane, _ = scenario([_answer("开始"), {"fail": "脚本失败"}, _answer("不应提交")])
    client, goal = _manual_start(panel, lane)
    assert _pump(lambda: lane.last_view.terminal_state == "failed" and not panel._busy, 10)
    # `_labels` 返回的是**字符串列表**：`"…" in 列表` 是整条相等，不是子串。原来这里
    # 断言的是完整句（旧措辞逐字相同）才对得上；换了措辞之后必须按子串判。
    assert _pump(lambda: any("上一轮没有成功" in text for text in _labels(panel)), 3)
    assert _read(client, goal)["budgetSpent"]["continuations"] == 1


def test_a_queued_message_runs_first_and_the_goal_resumes_after_it(scenario, monkeypatch):
    """用户排队优先：那一轮先跑，收口后按同一目标恢复自动续作（不是永久停）。

    改前（审计 P1）：`_ready` 只看 `queue_count()`，失败就 `return`，于是用户随手一句
    “进展如何？”就把自动续作链永久停掉，卡片还只写“未在运行，可继续”。现在决定留在
    `_deferred`：用户的这一轮先走，收口之后按引擎当前状态重读一次再续同一个目标。
    """
    panel, lane, _ = scenario([
        _answer("开始"),
        _answer("手动轮"),
        {"text": "自动一", "finishReason": "stop", "delayMs": 1200},
        {"text": "排队轮", "finishReason": "stop", "delayMs": 1200},
        {"text": "自动二", "finishReason": "stop", "delayMs": 400},
    ], assistant_harness_approval="allow")
    attempts = _count_goal_submissions(monkeypatch)
    client, goal = _manual_start(panel, lane, limit=3)
    # 手动那一轮收口后自动续作一被受理（继续作第 2 次）
    assert _pump(lambda: lane.turn is not None
                 and _read(client, goal)["budgetSpent"]["continuations"] == 2, 20), (
        _read(client, goal), panel.state_text())
    assert panel.queue_message("用户排队输入")
    controller = panel.goal_autocontinue
    assert _pump(lambda: controller._deferred is not None, 20), (
        _labels(panel), panel.state_text(), _read(client, goal))
    waiting = controller.status(goal)
    assert waiting is not None and waiting[0], waiting
    # 用户那一轮先跑完
    assert _pump(lambda: lane.last_view and lane.last_view.body == "排队轮" and not panel._busy, 30), (
        _labels(panel), panel.state_text())
    # 然后同一个目标自己接上（第 3 次续作，撞上显式上限后停）
    assert _pump(lambda: lane.last_view.body == "自动二" and not panel._busy, 30), (
        _labels(panel), panel.state_text(), _read(client, goal))
    assert _pump(lambda: _read(client, goal)["status"] == "paused", 15), _read(client, goal)
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 3
    assert record["consumedTurns"] == 3
    assert attempts == [goal, goal, goal], "排队之后又重复提交了续作"


@pytest.mark.parametrize("minimize", [False, True])
def test_answering_a_question_lets_the_same_turn_continue_the_goal(scenario, minimize, monkeypatch):
    """回答 `ask_user` 不是“用户插话”：这一轮接着收口，收口后照常续作。"""
    panel, lane, _ = scenario([
        _answer("开始"),
        _tool("user.ask", question="继续吗", defaultAnswer="继续"),
        _answer("这一轮结束"),
        _answer("自动续作"),
    ])
    client, goal = _manual_start(panel, lane, limit=2)
    attempts = _count_goal_submissions(monkeypatch)
    assert _pump(lambda: lane.pending_question(), 20)
    if minimize:
        panel.showMinimized()
        assert panel.isMinimized()
        assert lane.pending_question() is not None
        assert _read(client, goal)["budgetSpent"]["continuations"] == 1
    assert client.respond_question(
        lane.pending_question().prompt.respond_params("继续")).resolved
    assert _pump(lambda: lane.last_view and lane.last_view.body == "自动续作"
                 and not panel._busy, 30), (_labels(panel), panel.state_text())
    assert attempts == [goal], "回答提问后只能提交第二次续作"
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 2, (attempts, record)


def test_stopping_the_user_turn_does_not_resume_and_says_why(scenario):
    """/stop 是明确取消：不续，并且留一句看得见的原因（不是静默停）。"""
    panel, lane, _ = scenario([
        _answer("开始"),
        _answer("手动轮"),
        {"text": "自动一", "finishReason": "stop", "delayMs": 1200},
        {"text": "排队轮", "finishReason": "stop", "delayMs": 5000},
        _answer("不应提交"),
    ])
    client, goal = _manual_start(panel, lane, limit=4)
    assert _pump(lambda: lane.turn is not None
                 and _read(client, goal)["budgetSpent"]["continuations"] == 2, 20)
    assert panel.queue_message("用户排队输入")
    assert _pump(lambda: panel.goal_autocontinue._deferred is not None, 20)
    panel.stop_button.click()
    assert _pump(lambda: lane.last_view.terminal_state == "cancelled" and not panel._busy, 20)
    assert _pump(lambda: any("不再自动续作" in text or "自动续作已停" in text
                             for text in _labels(panel)), 10), _labels(panel)
    assert _read(client, goal)["budgetSpent"]["continuations"] == 2


def test_zero_engine_budget_never_starts_a_goal_turn(scenario):
    """0 轮是显式上限：卡片给加预算，不给必然被引擎拒的「继续」；不填就不发。"""
    panel, lane, _ = scenario([_answer("开始"), _answer("不应提交")])
    client, goal = _create_goal(panel, lane, limit=0)
    card = panel.goal_conversation_card
    assert _pump(lambda: any(edit.isVisible() for edit in
                             card.findChildren(QLineEdit, "assistant-goal-budget-add")), 15)
    assert not any(button.isVisible() and button.text() == "继续"
                   for button in card.findChildren(QPushButton))
    button = next(b for b in card.findChildren(QPushButton) if b.text() == "加预算并继续")
    assert not button.isEnabled(), "没有填金额时不许发"
    assert _pump(lambda: not panel._busy and lane.turn is None, 10)
    assert _read(client, goal)["consumedTurns"] == 0
    assert lane.last_view.body == "开始"


@pytest.mark.parametrize("limit", [1, 2])
def test_engine_continuation_cap_is_reported(scenario, limit):
    panel, lane, _ = scenario([_answer("开始"), _answer("手动轮"), _answer("自动一"),
                              _answer("不应提交")])
    client, goal = _manual_start(panel, lane, limit=limit)
    assert _pump(lambda: "达到续作上限" in _labels(panel), 8), (
        _read(client, goal), _labels(panel), panel.state_text())
    record = _read(client, goal)
    assert record["consumedTurns"] == limit
    assert lane.last_view.body == ("手动轮" if limit == 1 else "自动一")
    if limit == 2:
        assert record["status"] == "paused"


def test_goal_with_no_legacy_limit_can_run_more_than_twenty_automatic_turns(scenario):
    """没有本地轮数上限：24 轮由**引擎预算**收口，不是产品砍在第 20 轮。

    H 有一条真规则：连续 `STAGNATION_TURNS`（6）轮"工作区 / 判据证据 / 判据版本"全都没变，
    引擎会主动暂停目标（`no progress in the last 6 turns`）。脚本化 provider 只回文本、
    不碰工作区时，上一版这条用例于是在第 7 轮被**引擎**的这条闸停住——那是合法的
    "什么都没发生"，不是产品上限。所以这一版的每一轮都真的写一个文件进工作区：
    "还在干活"（工作区变了 ⇒ 不算停滞）与"判据还没过"（目标继续）同时成立，链才能跑
    到引擎预算。
    """
    limit = 24
    script = [_answer("开始")]
    for step in range(1, limit + 1):
        script.append({
            "text": "", "finishReason": "tool_use",
            "toolCalls": [{"name": "fs.write",
                           "arguments": {"path": f"progress-{step}.txt", "content": str(step)}}],
        })
        script.append(_answer(str(step)))
    script.append(_answer("不应提交"))
    panel, lane, _ = scenario(script, assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=limit)
    # 24 轮 × （一次工具调用 + 一次答复）：比本文件其它用例长一个量级，预算按此给。
    assert _pump(lambda: "达到续作上限" in _labels(panel), 120), _labels(panel)
    record = _read(client, goal)
    assert record["status"] == "paused"
    assert record["consumedTurns"] == limit
    assert lane.last_view.body == str(limit)


def test_goal_reaches_engine_cap_despite_a_lower_legacy_limit_and_without_a_timer(scenario, monkeypatch):
    from pet.assistant import goal_autocontinue

    class NoTimer:
        def __getattr__(self, name):
            pytest.fail(f"续作不应调用计时 API: {name}")

    monkeypatch.setattr(goal_autocontinue, "QTimer", NoTimer(), raising=False)
    monkeypatch.setattr(goal_autocontinue, "time", NoTimer(), raising=False)
    panel, lane, _ = scenario([_answer(text) for text in ("开始", "手动轮", "自动一", "自动二", "不应提交")],
                              assistant_goal_max_continuations=1)
    turns = []
    notify = panel._notify_harness_terminal

    def observe(view):
        notify(view)
        if view.body != "开始":
            turns.append((view.body, view.terminal_state, view.turn_id))

    monkeypatch.setattr(panel, "_notify_harness_terminal", observe)
    client, goal = _manual_start(panel, lane, limit=3)
    identity = lane.turn.identity
    assert _pump(lambda: "达到续作上限" in _labels(panel), 8), turns
    record = _read(client, goal)
    assert record["consumedTurns"] == 3, (record["budget"], record["status"], record["nextAction"], turns)
    assert record["status"] == "paused"
    assert record["budgetSpent"]["continuations"] == 3
    turns = [(body, state, len(client.usage(identity, turn_id=turn_id).requests))
             for body, state, turn_id in turns]
    assert turns == [(body, "delivered_unverified", 1) for body in ("手动轮", "自动一", "自动二")]
    print(f"自动续作=2；引擎累计续作=3；目标状态={record['status']}；停因=达到续作上限；每轮={turns}")


def test_replayed_terminal_preserves_live_question_and_stop(scenario, monkeypatch):
    panel, lane, _ = scenario([_answer("上一轮"),
                               _tool("user.ask", question="等回答", defaultAnswer="继续"),
                               _answer("不应回答")])
    old = []
    original = panel._notify_harness_terminal

    def record(view):
        original(view)
        if view.body == "上一轮":
            old.append(view)

    monkeypatch.setattr(panel, "_notify_harness_terminal", record)
    _manual_start(panel, lane)
    assert _pump(lambda: lane.pending_question(), 25)
    turn, card = lane.turn, lane.pending_question()
    params = card.prompt.respond_params("继续")
    lane._hop_instance().finished.emit(old[0])
    # 排队连接要过事件循环；用项目既有 pump 写法，禁用进程级 sendPostedEvents(None, …)
    # （那会把别的测试遗留对象的删除任务引爆到当前用例上）。
    _pump(lambda: False, 0.3)
    assert lane.turn is turn and panel._busy and lane.pending_question() is card, "旧终态清掉了当前回合"
    assert panel.stop_button.isVisible()
    panel.stop_button.click()
    assert _pump(lambda: lane.last_view.terminal_state == "cancelled", 15)
    from pet.harness_client.errors import HarnessRpcError

    with pytest.raises(HarnessRpcError, match="approval_already_resolved"):
        turn.client.respond_question(params)


def test_typed_machine_marker_remains_user_text(scenario):
    panel, lane, _ = scenario([_answer("收到")])
    text = "[feiyu:goal-autocontinue:v1] 19\n模型拟定的目标：这行是我打的"
    _send(panel, text)
    assert _pump(lambda: lane.last_view and not panel._busy, 15)
    assert lane.open_session(lane.harness_session_id())
    assert any(b.role == "user" and b.text() == text for b in panel._bubbles), "手打正文被改了作者"
    assert not any(label.text() == "自动继续目标（第 19 次）" for label in panel.findChildren(QLabel))


def test_the_close_bar_does_not_promise_progress_while_a_question_waits(scenario):
    """审计榜第 3 条：这一轮**正等你回答**时，关窗条不许说"会继续在后台跑"。

    改前那句话是写死的：点到关闭就承诺"重新打开助手可以查看进度"，而关窗之后它哪也没去
    ——问题仍没答、没有终态，用户重开不是"看进度"，而是必须回来答题。
    """
    from pet.assistant import close_confirm

    prompt = "实际用户给出的目标原话"
    panel, lane, _ = scenario([
        _tool("user.ask", question="继续吗？", defaultAnswer="继续"),
        _answer("答完才继续"),
    ], assistant_keep_running_on_close=True)
    _send(panel, prompt)
    assert _pump(lambda: lane.pending_question() is not None, 20), "这一问没有停下来等用户"
    card = lane.pending_question()
    try:
        panel.close_button.click()                 # 只是一句问话：零副作用
        strip = panel.close_confirm
        assert strip.is_open(), "关窗条没有摆出来"
        body = strip.text_label.text()
        assert body == close_confirm.KEEP_WAITING_ANSWER, body
        assert "会继续在后台跑" not in body, body
        assert "等你回答" in body, body
        strip.cancel_button.click()                # 「不关」：什么都不动
        assert lane.pending_question() is card
        assert panel.isVisible()
    finally:
        if panel.isVisible():
            panel.close_confirm.confirm_button.click()


def test_switching_autocontinue_back_on_resumes_the_waiting_goal(scenario):
    """真实设置开关 off→on 即按引擎事实续作：不用离开设置页，也不重放旧提交。"""
    panel, lane, _ = scenario(
        [_answer("开始"), _answer("手动续作"),
         {"text": "DONE 自动续作完成，等你核对。", "finishReason": "stop"}],
        assistant_goal_autocontinue=False)
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and not panel._busy, 20)
    client = lane.assistant().client()
    goal = client.call("goal.create", {
        "objective": OBJECTIVE, "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": "create-switch-off",
        "acceptance": {"mode": "all", "criteria": [_manual()]},
        "budget": {"maxContinuations": 25},
    })
    assert goal["accepted"], goal
    panel.goal_conversation_card.refresh()
    assert _pump(lambda: _button(panel, "展开判据"), 10)
    _button(panel, "展开判据").click()
    _button(panel, "继续").click()
    assert _pump(lambda: lane.last_view and lane.last_view.body == "手动续作"
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal["goalId"]))
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal["goalId"] in controller._deferred, 10), controller._deferred
    assert _read(client, goal["goalId"])["budgetSpent"]["continuations"] == 1
    assert lane.turn is None, "开关关着不许发起自动回合"

    panel.open_settings()
    page = panel.settings_host.ai_window().execution_page
    page.refresh()
    assert page.goal_autocontinue_toggle.isChecked() is False
    page.goal_autocontinue_toggle.click()          # off → on：写盘成功后触发重读

    assert _pump(lambda: lane.last_view and lane.last_view.body.startswith("DONE")
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal["goalId"]))
    record = _read(client, goal["goalId"])
    assert record["budgetSpent"]["continuations"] == 2, record
    assert record["status"] == "waiting_user", record     # DONE 只是提案，等用户核对
    assert _pump(lambda: controller._deferred == {}, 10), controller._deferred


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS CI offscreen 自动续作/预热/草稿超时基线时序差异（留后续核查）")
def test_a_fast_double_click_on_continue_resumes_and_submits_once(scenario, monkeypatch):
    """双击「继续」：只发一次 goal.resume、只提交一次（同一拍里的第二次不重复排队）。"""
    panel, lane, _ = scenario(
        [_answer("开始"), _answer("续作一轮"), _answer("不应再来一轮")],
        assistant_harness_approval="allow", assistant_goal_autocontinue=False)
    client, goal_id = _create_goal(panel, lane, limit=25)
    assert client.call("goal.pause", {"goalId": goal_id,
                                      "mutationId": "pause-for-double-click"})["accepted"]
    panel.goal_conversation_card.refresh()
    assert _pump(lambda: _button(panel, "继续"), 10), _labels(panel)

    calls = []
    original_call = client.call
    monkeypatch.setattr(client, "call",
                        lambda method, params=None: (calls.append(method)
                                                     or original_call(method, params)))
    submissions = []
    original_submit = harness_session.HarnessTurn.submit
    monkeypatch.setattr(harness_session.HarnessTurn, "submit",
                        lambda turn: (submissions.append(turn.submission)
                                      or original_submit(turn)))

    from shiboken6 import isValid as _q_valid

    # 等上一轮收尾/后台准备全部空闲再点第一击：goal_continue.submit 在 owner._busy 或
    # lane.turn 未清时会按设计拒收（retry_after），那不是双击本身要测的行为。
    assert _pump(lambda: not panel._busy and lane.turn is None
                 and not panel.goal_conversation_card._busy, 10), (
        panel._busy, lane.turn, _labels(panel))
    button = _button(panel, "继续")
    assert button is not None, _labels(panel)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    # 受理之后卡片当场禁用：第二次点击连信号都发不出来（真正的"只提交一次"还有
    # `goal_continue.submit` 的受理闸兜第二道）。
    assert not _q_valid(button) or not button.isEnabled(), (
        "第一次点完「继续」未当场失效", panel.goal_conversation_card._notice.text(), calls)
    if _q_valid(button):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)

    assert _pump(lambda: len(submissions) >= 1, 10), calls
    assert calls.count("goal.resume") == 1, calls
    assert len(submissions) == 1, submissions
    assert _pump(lambda: '"续作一轮"' in _published_model_texts(client)
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal_id))
    assert _read(client, goal_id)["budgetSpent"]["continuations"] == 1


@pytest.mark.parametrize("limit", [1, 2])
def test_goal_turn_request_budget_uses_the_durable_goal_budget(scenario, tmp_path, limit):
    from tests.test_assistant_budget_top_up import SPENT_REQUESTS

    workspace = tmp_path / "workspace"
    paths = [workspace / f"note-{index}.txt" for index in range(SPENT_REQUESTS)]
    spent = [_tool("fs.read", path=path.as_posix()) for path in paths]
    panel, lane, _ = scenario([_answer("先建目标"), *spent, _answer("预算用完"), _answer("恢复后的答复")],
                              assistant_harness_args=f"--max-requests {SPENT_REQUESTS}",
                              assistant_harness_approval="allow")
    for path in paths:
        path.write_text("note", encoding="utf-8")
    client, goal_id = _manual_start(panel, lane, limit=limit)
    if limit == 1:
        assert _pump(lambda: "达到续作上限" in _labels(panel), 12), _read(client, goal_id)
        assert lane.last_view.terminal_state == "budget_exhausted"
        assert lane._top_up_card is not None
        assert lane.grant_budget_top_up(), panel.state_text()
        assert _pump(lambda: not panel._busy and lane.last_view.body == "恢复后的答复", 12)
        assert lane.top_up_grant() is not None
        assert _read(client, goal_id)["budgetSpent"]["continuations"] == 1
    else:
        assert _pump(lambda: not panel._busy and lane.last_view.body == "恢复后的答复", 12), (
            lane.last_view.terminal_state, _read(client, goal_id))
        assert _read(client, goal_id)["budgetSpent"]["continuations"] == 2

def test_a_goal_continuation_restores_the_users_last_turn_for_top_up_and_a_new_round(
        scenario, tmp_path, monkeypatch):
    """续作回合不许把 `_last` 换成合成提示：追加预算和「不加预算，新开一轮」仍按用户原话走。"""
    from tests.test_assistant_budget_top_up import SPENT_REQUESTS

    workspace = tmp_path / "workspace"
    paths = [workspace / f"note-{index}.txt" for index in range(SPENT_REQUESTS)]
    spent = [_tool("fs.read", path=path.as_posix()) for path in paths]
    panel, lane, _ = scenario(
        [_answer("开始"), *spent, _answer("预算用完"), _answer("新开一轮")],
        assistant_harness_args=f"--max-requests {SPENT_REQUESTS}",
        assistant_harness_approval="allow")
    for path in paths:
        path.write_text("note", encoding="utf-8")
    client, goal_id = _manual_start(panel, lane, limit=1)
    assert _pump(lambda: "达到续作上限" in _labels(panel), 12), _read(client, goal_id)
    assert lane._last["user_text"] == "开始", lane._last
    assert lane._last["original_user_text"] == "开始", lane._last
    assert lane._last["goal_id"] == goal_id, lane._last

    submissions = []
    original = harness_session.HarnessTurn.submit

    def capture(turn):
        submissions.append(turn.submission)
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "submit", capture)
    card = lane._top_up_card
    assert card is not None, "预算耗尽之后没有页内入口"
    card.keep_button.click()
    assert _pump(lambda: lane.last_view and lane.last_view.body == "新开一轮"
                 and not panel._busy, 20), (panel.state_text(), _read(client, goal_id))
    payload = submissions[-1].payload
    assert "goalContinuation" not in payload, payload
    assert payload["context"]["structured"]["originalUserText"]["text"] == "开始", payload
    assert _read(client, goal_id)["budgetSpent"]["continuations"] == 1


def test_submit_review_waits_for_the_person_instead_of_buying_another_turn(scenario):
    """H 的 `waiting_review`：工作已提交验收，自动续作必须停在等你签认。

    `goal.update(submit_review)` 收口后，机器判据全过、只剩 manual 那一条 ⇒ 引擎记
    `waiting_review`。产品这一侧以前根本不投影这一档：卡片不上屏、人无处签认。这条
    用真引擎跑完整条链——建目标、续作回合写产物并提交验收、停住、本人签认、完成——
    并且钉住"停在验收时没有再买一轮"。
    """
    goal_id = "goal:review-e2e"
    script = [
        _answer("开始"),
        {"text": "", "finishReason": "tool_use", "toolCalls": [
            {"name": "fs.write",
             "arguments": {"path": "report.txt", "content": "report content"}},
            {"name": "goal.update",
             "arguments": {"goalId": goal_id, "status": "submit_review"}},
        ]},
        _answer("已提交验收。"),
        _answer('{"verdict":"pass","reason":"报告已落盘并覆盖目标","findings":[]}'),
        _answer("不应提交"),
    ]
    panel, lane, _ = scenario(script, assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and not panel._busy, 20)
    client = lane.assistant().client()
    created = client.call("goal.create", {
        "goalId": goal_id, "objective": OBJECTIVE,
        "confirmedBy": "user_clicked_continue_until_done", "mutationId": "create-review",
        "acceptance": {"mode": "all", "criteria": [
            {"id": "file", "statement": "报告落盘", "required": True, "kind": "artifact",
             "independence": "machine",
             "evidence": {"path": "report.txt", "expect": {"exists": True}}},
            _manual("manual:review", "报告内容由我核对"),
        ]},
        "budget": {"maxContinuations": 5},
    })
    assert created["accepted"], created
    panel.goal_conversation_card.refresh()
    assert _pump(lambda: _button(panel, "展开判据") is not None, 10), _labels(panel)
    _button(panel, "展开判据").click()
    assert _pump(lambda: _button(panel, "继续") is not None, 10), _labels(panel)
    _button(panel, "继续").click()
    assert _pump(lambda: lane.last_view and lane.last_view.body == "已提交验收。"
                 and not panel._busy, 40), (_labels(panel), _read(client, goal_id))
    assert _decision_done(panel)
    record = _read(client, goal_id)
    assert record["status"] == "waiting_review", record
    assert record["budgetSpent"]["continuations"] == 1, record
    assert lane.turn is None, "等待验收不是再来一轮"
    assert _pump(lambda: any(text.startswith("待你验收：") for text in _labels(panel)), 20), (
        _labels(panel))

    # 收口那一拍会排队一次重读：重读期间卡片不置灰（点击照常受理，作用的是引擎当前
    # 事实）。这里只等这张卡可用，好让下面的签认拿起刚读回来的判据行。
    assert _pump(lambda: panel.goal_conversation_card.isEnabled(), 10), _labels(panel)
    note = next(editor for editor in panel.goal_conversation_card.findChildren(QLineEdit)
                if editor.isVisible())
    note.setText("报告内容我逐行核过")
    _button(panel, "签认").click()
    assert _pump(lambda: _read(client, goal_id)["status"] == "completed", 20), (
        {
            key: _read(client, goal_id).get(key)
            for key in ("status", "uncovered", "coverageObligation", "lastReview", "nextAction")
        },
        [
            {
                key: item.get(key)
                for key in ("criterionId", "goalRevision", "workspaceDigest", "attempt",
                            "independence", "passed")
            }
            for item in _read(client, goal_id)["evidence"]
        ],
        _labels(panel),
    )
    assert _pump(lambda: any(text.startswith("目标已完成：") for text in _labels(panel)), 20), (
        _labels(panel))


def test_show_after_switch_only_continues_in_the_original_history(scenario, monkeypatch):
    panel, lane, config = scenario([_answer('开始'), _answer('A 的私有答复'),
                                    _answer('B 的普通答复'), _answer('A 的下一轮')],
                                   assistant_harness_approval='allow', assistant_goal_autocontinue=False)
    controller = panel.goal_autocontinue
    client, goal_id = _manual_start(panel, lane, limit=2)
    assert _pump(lambda: goal_id in controller._deferred and not panel._busy, 20)
    origin = lane.composer_owner()
    attempts = []
    original = harness_session.HarnessTurn.submit

    def observe(turn):
        attempts.append((turn.identity, turn.submission.payload.get('goalContinuation')))
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, 'submit', observe)
    panel.new_session()
    _send(panel, '去 B')
    assert _pump(lambda: lane.last_view and lane.last_view.body == 'B 的普通答复' and not panel._busy, 20)
    assert lane.composer_owner().session_id != origin.session_id
    config.set('assistant_goal_autocontinue', True)
    panel.hide()
    panel.show()
    controller.reconsider()
    assert _pump(lambda: controller._pending is None and controller._discovering is None, 10)
    assert len(attempts) == 1 and attempts[0][1] is None
    assert _read(client, goal_id)['consumedTurns'] == 1
    assert goal_id in controller._deferred
    assert panel.select_session(origin.session_id)
    assert _pump(lambda: lane.last_view and lane.last_view.body == 'A 的私有答复', 15)
    controller.reconsider()
    assert _pump(lambda: lane.last_view and lane.last_view.body == 'A 的下一轮' and not panel._busy, 20)
    assert len(attempts) == 2 and origin.matches(attempts[-1][0])
    assert attempts[-1][1]['goalId'] == goal_id
    assert _read(client, goal_id)['consumedTurns'] == 2
