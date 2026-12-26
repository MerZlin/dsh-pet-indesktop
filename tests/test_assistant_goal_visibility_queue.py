"""隐藏/最小化里的自动续作，和有界等待区的溢出语义。

两件事各自钉在一条线上：

* **可见性不是资格**：窗口隐藏或最小化时，预算充足、没有等输入的目标照常按引擎当前
  事实续作，不为"看得见"而空转；真实的暂停、取消仍阻断，并且留下看得见的原因。
* **有界不等于丢弃**：等待区三级（主队列 / 候补 / 没排上）只往下一级退，绝不挤掉
  已经排着的那条；候补升上来的时候按引擎当前事实重读，不重放当时的旧决定。第 33 条
  目标因此有自己的一句原因，而不是把第 1 条静默挤掉。
* **停掉的不留在等待区**：发现、补位、重读三条路都以"已停目标不在队列里"为前提；一条
  残留会被重读反复挑中（既不推进也不出队），`goal.read` 就成环了。
"""

from unittest.mock import patch

import pytest

from pet.assistant import goal_autocontinue as autocontinue
from tests.test_assistant_goal_autocontinue import (
    _answer, _artifact, _count_goal_submissions, _decision_done, _goal, _labels, _manual_start,
    _model_goal, _read, _send, scenario,
)
from tests.test_assistant_harness_sessions import _pump

#: 机器判据一直没满足：目标留在 `active`，所以自动续作有下一轮可买。
_MISSING = _artifact("still-missing", "missing.txt")


@pytest.mark.parametrize("hide_method", ["hide", "showMinimized"])
def test_a_hidden_panel_keeps_continuing_without_being_restored(scenario, hide_method):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """隐藏 / 最小化里连跑两轮续作：不靠恢复可见，也不生成新的用户消息。"""
    panel, lane, _ = scenario(
        [_model_goal("开始", criteria=[_MISSING]), _answer("已记下目标"),
         {"text": "自动一", "finishReason": "stop", "delayMs": 300},
         {"text": "自动二", "finishReason": "stop", "delayMs": 300}],
        assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.turn is not None, 15)
    getattr(panel, hide_method)()
    client = lane.assistant().client()
    goal = _goal(client)
    goal_id = goal["goalId"]
    assert _pump(lambda: _read(client, goal_id)["budgetSpent"]["continuations"] >= 2, 40), (
        _read(client, goal_id), panel.state_text())
    assert lane.pending_question() is None, "这一条目标没在等输入，不该为它停下来"
    assert [bubble.text() for bubble in panel._bubbles if bubble.role == "user"] == ["开始"]
    assert not panel.isVisible() if hide_method == "hide" else panel.isMinimized()


def test_a_hidden_panel_obeys_an_engine_pause_and_keeps_the_status(scenario):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """隐藏时引擎把目标暂停了：不买下一轮，恢复可见后卡片照实说「已暂停」。"""
    panel, lane, _ = scenario(
        [_model_goal("开始", criteria=[_MISSING]),
         {"text": "已记下目标", "finishReason": "stop", "delayMs": 1500},
         _answer("不应提交")],
        assistant_harness_approval="allow")
    _send(panel, "开始")
    client = lane.assistant().client()
    goal = _goal(client)
    goal_id = goal["goalId"]
    panel.hide()
    paused = client.call("goal.pause", {"goalId": goal_id, "mutationId": "hidden-pause",
                                        "expectedRevision": goal["storedRevision"]})
    assert paused["status"] == "paused"
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 30)
    assert _decision_done(panel)
    assert _read(client, goal_id)["budgetSpent"]["continuations"] == 0
    assert not panel.isVisible()
    panel.show()
    assert _pump(lambda: any("已暂停" in text for text in _labels(panel)), 15), _labels(panel)


def test_a_hidden_panel_keeps_a_user_stop_and_leaves_the_reason(scenario):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """隐藏时按停止仍是明确取消：不续作，原因上屏（不是"看不见就算了"）。"""
    panel, lane, _ = scenario(
        [_answer("开始"), _answer("手动轮"),
         {"text": "自动一", "finishReason": "stop", "delayMs": 3000},
         _answer("不应提交")],
        assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=4)
    assert _pump(lambda: _read(client, goal)["budgetSpent"]["continuations"] == 2, 20), (
        _read(client, goal), panel.state_text())
    panel.hide()
    panel.stop_button.click()
    assert _pump(lambda: lane.last_view.terminal_state == "cancelled" and not panel._busy, 25)
    assert _read(client, goal)["budgetSpent"]["continuations"] == 2
    panel.show()
    assert _pump(lambda: any("不再自动续作" in text or "自动续作已停" in text
                             for text in _labels(panel)), 10), _labels(panel)


def test_the_33rd_waiting_goal_gets_its_own_reason_and_the_first_keeps_its_place(scenario):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """第 33 条进候补、第 65 条进「这次没排上」，各有自己的原因；最早那条始终在原位。"""
    panel, lane, _ = scenario([_answer("开始")], assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    first = "goal:g000"
    for index in range(autocontinue._DEFERRED_GOALS + 1):
        controller._defer(f"goal:g{index:03d}", f"turn:g{index:03d}-1", 0)
    assert len(controller._deferred) == autocontinue._DEFERRED_GOALS
    assert next(iter(controller._deferred)) == first, "最早的那条被挤到了后面"
    overflowed = f"goal:g{autocontinue._DEFERRED_GOALS:03d}"
    assert overflowed in controller._overflow
    assert "队列已满" in controller.parked_state(overflowed), controller.parked_state(overflowed)

    bound = autocontinue._DEFERRED_GOALS + autocontinue._OVERFLOW_GOALS
    for index in range(autocontinue._DEFERRED_GOALS + 1, bound + 1):
        controller._defer(f"goal:g{index:03d}", f"turn:g{index:03d}-1", 0)
    assert len(controller._overflow) == autocontinue._OVERFLOW_GOALS
    refused = f"goal:g{bound:03d}"
    assert refused in controller._refused, "候补满了之后那条没有记下来"
    assert "没排上" in controller.parked_state(refused)
    assert first in controller._deferred, "候补满了之后，最早那条仍在原位"
    notice = panel._problems.get(autocontinue.PROBLEM_QUEUE_CAPACITY)
    assert notice and "候补已满" in notice[0] and refused in notice[1], notice

    # 连「记着」那一级也满：不驱逐任何已在队里的，点名拒掉新的这条
    for index in range(bound + 1, bound + autocontinue._REFUSED_GOALS):
        controller._defer(f"goal:g{index:03d}", f"turn:g{index:03d}-1", 0)
    assert len(controller._refused) == autocontinue._REFUSED_GOALS
    controller._defer("goal:beyond", "turn:beyond-1", 0)
    assert "goal:beyond" not in controller._deferred and "goal:beyond" not in controller._overflow
    assert "goal:beyond" not in controller._refused, "三级都满时假装排上了"
    assert first in controller._deferred, "拒新的那条时挤掉了最早的"
    assert "goal:beyond" in panel._problems[autocontinue.PROBLEM_QUEUE_CAPACITY][1]


def test_an_overflowed_goal_is_re_read_from_the_engine_before_it_continues(scenario, monkeypatch):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """候补里的目标在等的这段时间被引擎暂停：升上来以后按当前事实停住，不重放旧决定。"""
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 0)
    panel, lane, _ = scenario([_answer("开始"), _answer("手动续作"), _answer("不应提交")],
                              assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=5)
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal in controller._overflow, 20), (
        controller._deferred, controller._overflow, panel.state_text())
    assert "候补" in controller.parked_state(goal)
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 1, record
    paused = client.call("goal.pause", {"goalId": goal, "mutationId": "overflow-pause",
                                        "expectedRevision": record["storedRevision"]})
    assert paused["status"] == "paused"

    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 32)
    controller.reconsider()
    assert _pump(lambda: not controller._deferred and not controller._overflow, 20), (
        controller._deferred, controller._overflow)
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 1, "候补升上来把旧决定重放了一遍"
    assert record["status"] == "paused", record


def test_a_promoted_goal_is_read_again_before_it_continues(scenario, monkeypatch):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """候补升上来、目标仍然 active：先按当前记录核对，再续一轮（不重放旧提交）。"""
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 0)
    panel, lane, _ = scenario([_answer("开始"), _answer("手动续作"),
                               {"text": "候补之后的一轮", "finishReason": "stop", "delayMs": 300}],
                              assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=5)
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal in controller._overflow, 20), (
        controller._deferred, controller._overflow, panel.state_text())
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 32)
    controller.reconsider()
    assert _pump(lambda: lane.last_view and lane.last_view.body == "候补之后的一轮"
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal))
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 2, record


def test_switching_autocontinue_on_twice_submits_once(scenario, monkeypatch):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """off→on 一次就够：再回一次对话页 / 再触发一次重读，不再重复提交。"""
    attempts = _count_goal_submissions(monkeypatch)
    panel, lane, _ = scenario(
        [_answer("开始"), _answer("手动续作"),
         {"text": "自动一轮", "finishReason": "stop", "delayMs": 200},
         _answer("不应再来一轮")],
        assistant_harness_approval="allow", assistant_goal_autocontinue=False)
    client, goal = _manual_start(panel, lane, limit=2)
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal in controller._deferred, 20), controller._deferred
    assert lane.turn is None, "开关关着不许发起自动回合"
    manual = len(attempts)                 # 手动点「继续」那一次
    assert manual == 1, attempts

    panel.open_settings()
    page = panel.settings_host.ai_window().execution_page
    page.refresh()
    assert page.goal_autocontinue_toggle.isChecked() is False
    page.goal_autocontinue_toggle.click()

    assert _pump(lambda: lane.last_view and lane.last_view.body == "自动一轮"
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal))
    assert _read(client, goal)["status"] == "paused", _read(client, goal)
    automatic = len(attempts)
    assert automatic == manual + 1, attempts
    controller.reconsider()
    controller.reconsider()
    assert _pump(lambda: not controller._deferred and not controller._overflow, 10), (
        controller._deferred, controller._overflow)
    assert len(attempts) == automatic, f"off→on 之后又重复提交了：{attempts}"


def test_the_33rd_turn_binding_read_keeps_the_earliest_and_reports_capacity(scenario):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """「这一轮绑定了哪些目标」的读：第 33 条不再删掉第 1 条，满了点名拒新的那一轮。

    改前这里是固定 32 条的字典：第 33 条一到就把最早那条 `del` 掉（只留一句按回合的
    诊断），于是最早那条目标静默失去续作。现在多一级候补，轮到时照旧去 store 重读。
    """
    panel, lane, _ = scenario([_answer("开始")], assistant_harness_approval="allow")
    _send(panel, "开始")
    assert _pump(lambda: lane.last_view and lane.last_view.is_terminal and not panel._busy, 20)
    controller = panel.goal_autocontinue
    view = lane.last_view
    controller._discovery_queue.clear()
    controller._discovery_overflow.clear()
    first = "turn:q000"
    for index in range(autocontinue._SEEN_TURNS + 1):
        controller._queue_discovery(f"turn:q{index:03d}", lane, view)
    assert len(controller._discovery_queue) == autocontinue._SEEN_TURNS
    assert next(iter(controller._discovery_queue)) == first, "最早那一轮被驱逐了"
    overflowed = f"turn:q{autocontinue._SEEN_TURNS:03d}"
    assert overflowed in controller._discovery_overflow

    bound = autocontinue._SEEN_TURNS + autocontinue._OVERFLOW_GOALS
    for index in range(autocontinue._SEEN_TURNS + 1, bound):
        controller._queue_discovery(f"turn:q{index:03d}", lane, view)
    assert len(controller._discovery_overflow) == autocontinue._OVERFLOW_GOALS
    controller._queue_discovery("turn:beyond", lane, view)
    assert "turn:beyond" not in controller._discovery_queue, "候补满了还假装排上了"
    assert "turn:beyond" not in controller._discovery_overflow
    assert first in controller._discovery_queue, "拒新的那一轮时挤掉了最早的"
    notice = panel._problems.get(autocontinue.PROBLEM_DISCOVERY_CAPACITY)
    assert notice and "turn:beyond" in notice[1], notice

    controller._discovery_queue.pop(first)
    controller._promote_discovery()
    assert len(controller._discovery_queue) == autocontinue._SEEN_TURNS
    assert overflowed in controller._discovery_queue, "腾出位置后候补没有补回来"


def test_a_stale_basis_is_retried_from_the_goals_own_settled_turn(
        scenario, monkeypatch):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """等过用户那一轮之后，抄下来的基准回合已经过时：按目标自己的回合重试，不判死。

    主队列里那份决定可能等过用户的一轮（用户在那一轮用 `goal.update` 改过目标，正是
    「恢复旧目标」那条路）。拿旧基准去提交会被目标自己的回执拒掉——那一次什么都没提交，
    所以按当前修订的已结算回合再试一次不算重放。
    """
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 0)
    panel, lane, _ = scenario([_answer("开始"), _answer("手动续作"),
                               {"text": "基准过时之后的一轮", "finishReason": "stop",
                                "delayMs": 200}],
                              assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=5)
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal in controller._overflow, 20), (
        controller._deferred, controller._overflow, panel.state_text())
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 1, record

    controller._overflow.clear()
    controller._deferred[goal] = ("turn:stale-basis", 2, lane.composer_owner())   # 白盒：一份过时的决定
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 32)
    controller.reconsider()
    assert _pump(lambda: lane.last_view and lane.last_view.body == "基准过时之后的一轮"
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal))
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 2, record
    assert controller.status(goal)[1] == "", controller.status(goal)


def _refused_scenario(status_by_goal):
    """假面板 + 可控 `goal.read`：把「被拒的那条重读时引擎说什么」拿在手里。"""
    from tests import test_goal_records_product_regressions as regr

    app, panel, goal, lane = regr._scenario(config=regr._Switch(True))
    work, reads, sent = [], [], []

    def read(method, params):
        goal_id = params["goalId"]
        reads.append(goal_id)
        return {"goalId": goal_id, "storedRevision": 5,
                "status": status_by_goal.get(goal_id, "active"),
                "decision": "continue", "uncovered": ["check"]}

    def submit(owner, connection, card, *, automatic_number, after_turn):
        sent.append(card.goal_id)
        return True, ""

    panel.client.call = read
    return regr, app, panel, goal, lane, work, reads, sent, submit


def test_a_refused_goal_is_re_read_and_gets_its_turn_once_a_slot_frees():
    """候补也满而被拒的目标：位置一腾出来就按 store 当前事实重读，并且只买一轮。"""
    regr, app, panel, goal, lane, work, reads, sent, submit = _refused_scenario({})
    auto = autocontinue
    with patch.object(auto, "goal_connection", return_value=panel.connection), \
            patch.object(auto, "goals_bound_to_turn", return_value=()), \
            patch.object(auto, "run_action", side_effect=lambda fn, recv: work.append((fn, recv))), \
            patch.object(auto, "submit", side_effect=submit):
        for index in range(auto._DEFERRED_GOALS + auto._OVERFLOW_GOALS):
            goal._defer(f"goal:{index}", f"turn:{index}", 0)
        goal._defer("goal:refused", "turn:refused", 0)
        assert "goal:refused" in goal._refused
        assert "没排上" in goal.parked_state("goal:refused")
        assert reads == [] and sent == [], "被拒时什么都没读、也没提交"

        goal.stop_goal("goal:0")                           # 腾出一个位置
        regr._finish(lane, goal, regr._view("turn:user"))  # 下一轮收口：轮到它
        while work:
            regr._run_work(work)
    assert "goal:refused" in reads, reads
    assert reads.count("goal:refused") == 1, reads
    assert sent.count("goal:refused") == 1, sent
    panel.close()
    app.processEvents()


def test_a_refused_goal_the_engine_paused_is_not_revived():
    """被拒期间引擎暂停/取消了它：升上来照样重读，但一轮都不买（不复活）。"""
    regr, app, panel, goal, lane, work, reads, sent, submit = _refused_scenario(
        {"goal:paused": "paused", "goal:cancelled": "cancelled"})
    auto = autocontinue
    with patch.object(auto, "goal_connection", return_value=panel.connection), \
            patch.object(auto, "goals_bound_to_turn", return_value=()), \
            patch.object(auto, "run_action", side_effect=lambda fn, recv: work.append((fn, recv))), \
            patch.object(auto, "submit", side_effect=submit):
        for index in range(auto._DEFERRED_GOALS + auto._OVERFLOW_GOALS):
            goal._defer(f"goal:{index}", f"turn:{index}", 0)
        goal._defer("goal:paused", "turn:paused", 0)
        assert "goal:paused" in goal._refused
        goal.stop_goal("goal:0")
        regr._finish(lane, goal, regr._view("turn:user"))
        while work:
            regr._run_work(work)
    assert "goal:paused" in reads, reads
    assert "goal:paused" not in sent, sent
    panel.close()
    app.processEvents()


def test_a_refused_goal_gets_one_automatic_turn_after_the_panel_reopens(
        scenario, monkeypatch):  # noqa: F811 - 复用自动续作那组用例的 scenario 夹具
    """候补也满而被拒的目标：重开助手时按 store 当前事实重读，补上那一轮，且只补一次。"""
    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 0)
    monkeypatch.setattr(autocontinue, "_OVERFLOW_GOALS", 0)
    attempts = _count_goal_submissions(monkeypatch)
    panel, lane, _ = scenario([_answer("开始"), _answer("手动续作"),
                               {"text": "没排上之后的一轮", "finishReason": "stop", "delayMs": 200}],
                              assistant_harness_approval="allow")
    client, goal = _manual_start(panel, lane, limit=2)
    controller = panel.goal_autocontinue
    assert _pump(lambda: goal in controller._refused, 20), (
        controller._deferred, controller._overflow, controller._refused, panel.state_text())
    assert "没排上" in controller.parked_state(goal), controller.parked_state(goal)
    assert len(attempts) == 1, attempts

    monkeypatch.setattr(autocontinue, "_DEFERRED_GOALS", 32)
    monkeypatch.setattr(autocontinue, "_OVERFLOW_GOALS", 32)
    panel.hide()
    panel.show()                                  # 重开助手：一次真实的既有事件
    assert _pump(lambda: lane.last_view and lane.last_view.body == "没排上之后的一轮"
                 and not panel._busy, 30), (panel.state_text(), _read(client, goal))
    record = _read(client, goal)
    assert record["budgetSpent"]["continuations"] == 2, record
    assert record["status"] == "paused", record      # 撞上 2 轮上限，不再买
    assert _decision_done(panel), (controller._deferred, controller._overflow, controller._refused)
    assert not controller._refused and not controller._overflow and not controller._deferred

    panel.hide()
    panel.show()
    panel.hide()
    panel.show()                                  # 再重开两次：幂等，不重复提交
    assert _decision_done(panel)
    assert len(attempts) == 2, f"重开又补了一轮：{attempts}"


def _stopped_turn(turn):
    """lane 上最新的一帧：另一轮已经被叫停（迟到绑定读的停因从这里算出来）。"""
    from tests import test_goal_records_product_regressions as regr

    view = regr._view(turn)
    view.terminal_state = autocontinue.TERMINAL_CANCELLED
    return view


def _drain(work, limit=64):
    """有界地把排队的工作跑完，返回还剩几件：>0 就是有人在成环地排下一件。"""
    from tests import test_goal_records_product_regressions as regr

    for _ in range(limit):
        if not work:
            break
        regr._run_work(work)
    return len(work)


def test_a_goal_stopped_by_a_late_binding_read_leaves_the_waiting_area():
    """绑定读迟到、另一轮已被叫停：被停的目标必须当场离开等待区。

    改前 `_discovered` 只写停因、不摘队列条目：那条目标既不推进（`_advance` 跳过已停）
    也不出队，下一次 `_after_decision` 又把它挑中去 `goal.read`——永不停止的重读环。
    """
    regr, app, panel, goal, lane, work, reads, sent, submit = _refused_scenario({})
    auto = autocontinue
    view = regr._view("turn:create")
    pending = ("turn:create", lane, view, panel.client)
    with patch.object(auto, "goal_connection", return_value=panel.connection), \
            patch.object(auto, "goals_bound_to_turn", return_value=("goal:late",)), \
            patch.object(auto, "run_action",
                         side_effect=lambda fn, recv: work.append((fn, recv))), \
            patch.object(auto, "submit", side_effect=submit):
        goal._defer("goal:late", "turn:old", 0)
        assert "goal:late" in goal._deferred
        lane.last_view = _stopped_turn("turn:other")
        goal._discovering = pending
        goal._discovered(pending, {"goal:late": "turn:create"}, "")

        assert goal._stop_reasons["goal:late"] == auto._TURN_CANCELLED
        assert "goal:late" not in goal._deferred, "已停的目标还留在等待区"
        assert goal.parked_state("goal:late") == "", goal.parked_state("goal:late")
        assert _drain(work) == 0, "已停的目标还在被反复重读（等待区残留成环）"
        assert reads.count("goal:late") == 0, reads
    panel.close()
    app.processEvents()


def test_a_stopped_goal_in_a_lower_tier_is_never_promoted():
    """补位级联不许把已停目标搬上来：过滤必须发生在级联**之前**。

    改前先级联（`_refused` → `_overflow` → `_deferred`）再过滤 `_stop_reasons`：等过滤
    执行时那条早就被搬进候补了，注释里的"不复活"与代码行为不符，配合重读即成环。
    """
    regr, app, panel, goal, lane, work, reads, sent, submit = _refused_scenario({})
    auto = autocontinue
    for index in range(auto._DEFERRED_GOALS + auto._OVERFLOW_GOALS):
        goal._defer(f"goal:{index}", f"turn:{index}", 0)
    goal._refused["goal:ghost"] = ("turn:ghost", 0)      # 白盒：一条已停目标的残留
    goal._stop_reasons["goal:ghost"] = auto._USER_STOPPED
    goal._deferred.pop("goal:0")                        # 腾出一个位置

    assert goal._promote(), "腾出位置之后一条都没补上来"
    assert not goal._promote(), "补位不幂等：再补一次还说挪动了"
    assert "goal:ghost" not in goal._overflow, "已停的目标被补进了候补"
    assert "goal:ghost" not in goal._deferred
    assert "goal:ghost" not in goal._refused
    assert goal.parked_state("goal:ghost") == ""
    panel.close()
    app.processEvents()


def test_a_stopped_goal_left_in_the_queue_is_never_re_read():
    """漏在队列里的已停目标只许被清掉：重读路径不许把它挑中（有界调用次数反证）。"""
    regr, app, panel, goal, lane, work, reads, sent, submit = _refused_scenario({})
    auto = autocontinue
    view = regr._view("turn:user")
    with patch.object(auto, "goal_connection", return_value=panel.connection), \
            patch.object(auto, "goals_bound_to_turn", return_value=()), \
            patch.object(auto, "run_action",
                         side_effect=lambda fn, recv: work.append((fn, recv))), \
            patch.object(auto, "submit", side_effect=submit):
        goal._deferred["goal:ghost"] = ("turn:0", 0)     # 白盒：已停 + 残留
        goal._stop_reasons["goal:ghost"] = auto._USER_STOPPED
        regr._finish(lane, goal, view)

        assert "goal:ghost" not in goal._deferred, "已停的目标还排在队列里"
        assert _drain(work) == 0, "已停的目标还在被反复重读（等待区残留成环）"
        assert reads.count("goal:ghost") == 0, reads
        assert not sent
    panel.close()
    app.processEvents()
