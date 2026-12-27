"""已覆盖的产物仍可等待独立评审。走终态、goal.read、按修订读库、提交正文这条链。"""

import pytest

from pet.assistant import goal_autocontinue as auto
from tests import test_assistant_goal_continue_window as store
from tests import test_goal_records_product_regressions as regr


@pytest.fixture
def card():
    return {
        "kind": "goal.read", "goalId": store.GOAL, "storedRevision": 3, "revision": 1,
        "objective": "完成报告", "status": "active", "decision": "continue",
        "nextAction": "the independent evaluator did not accept this turn (fail)",
        "budgetSpent": {"continuations": 1, "workRequests": 1, "activeMs": 10},
        "consumedTurns": 1, "uncovered": [],
        "acceptance": {"mode": "all", "judge": "evaluator", "criteria": [{
            "id": "report", "kind": "artifact", "statement": "报告已落盘", "required": True,
            "independence": "machine", "evidence": {"path": "report.txt", "expect": {"exists": True}},
        }]},
        "evidence": [{"criterionId": "report", "passed": True, "goalRevision": 1,
                      "independence": "machine", "attempt": 1, "evidenceRef": "sha256:" + "a" * 64}],
    }


@pytest.fixture
def turn(tmp_path, monkeypatch, card):
    app, panel, goal, lane = regr._scenario(config=regr._Switch(True))
    try:
        app.processEvents()
        panel.goal_action_history = None
        panel.connection.store_root = str(store._store(tmp_path, long=False))
        work = []
        monkeypatch.setattr(auto, "goal_connection", lambda owner: owner.connection)
        monkeypatch.setattr(auto, "run_action", lambda fn, receive: work.append((fn, receive)))

        def read(method, params):
            assert (method, params) == ("goal.read", {"goalId": store.GOAL})
            return card

        panel.client.call = read
        lane.send_text = lambda body, **kw: panel.sent.append((body, kw)) or True
        lane.turn = regr._turn(panel.client, store.GOAL, turn_id=store.TURN)
        goal.turn_accepted(lane.turn)
        regr._finish(lane, goal, regr._view(store.TURN))
        assert len(work) == 1
        yield panel, goal, work
        assert not work
        assert goal._pending is None
    finally:
        panel.close()
        app.processEvents()


def test_covered_artifact_continues_on_current_engine_decision(turn):
    panel, goal, work = turn
    regr._run_work(work)
    assert len(panel.sent) == 1, goal.status(store.GOAL)
    body, wire = panel.sent[0]
    assert wire["goal_continuation"] == {"goalId": store.GOAL, "expectedRevision": 3}
    assert wire["automatic_goal_number"] == 2
    assert "末轮答复正文" in body and "[report] 报告已落盘" in body
    assert "未覆盖判据" not in body
    assert goal.status(store.GOAL) is None


@pytest.mark.parametrize(("changes", "reason"), [
    pytest.param(dict(status="completed", decision="complete", nextAction="acceptance covered"),
                 "已完成", id="passed"),
    pytest.param(dict(status="paused", decision="pause", nextAction="the independent evaluator cannot run"),
                 "暂停", id="unavailable"),
    pytest.param(dict(status="paused", decision="pause", nextAction="no progress in the last 6 turns",
                      consumedTurns=7, budgetSpent={"continuations": 7}), "暂停", id="stagnation"),
    pytest.param(dict(status="paused"), "暂停", id="paused-after-continue"),
    pytest.param(dict(status="cancelled", decision="cancelled"), "取消", id="cancelled"),
    pytest.param(dict(status="waiting_user", decision="ask_user"), "等你回答", id="waiting-user"),
    pytest.param(dict(status="waiting_review", decision="ask_user"), "等你验收", id="waiting-review"),
    pytest.param(dict(status="blocked", decision="blocked"), "阻塞", id="blocked"),
    pytest.param(dict(budget={"maxContinuations": 1}), "续作上限", id="budget"),
    pytest.param(dict(budgetSpent={"continuations": 2}), "未结算", id="unsettled"),
    pytest.param(dict(decision="pause"), "暂停", id="decision-veto"),
    pytest.param(dict(storedRevision=4), "当前修订", id="revision-mismatch"),
])
@pytest.mark.parametrize('uncovered', [[], ['report']], ids=['covered', 'uncovered'])
def test_covered_artifact_respects_stops(turn, card, changes, reason, uncovered):
    panel, goal, work = turn
    card.update(changes, uncovered=uncovered)
    regr._run_work(work)
    assert not panel.sent
    _, stop, running = goal.status(store.GOAL)
    assert not running and reason in stop
    assert "没有未覆盖判据" not in stop
    if card["decision"] == "pause":
        assert "由你暂停" not in stop


def test_replan_uses_the_engine_decision_without_reading_prose(turn, card):
    panel, goal, work = turn
    card.update(decision="replan", uncovered=["report"], evidence=[], nextAction="")
    regr._run_work(work)
    assert len(panel.sent) == 1, goal.status(store.GOAL)
    assert "未覆盖判据：\n- [report] 报告已落盘" in panel.sent[0][0]


def test_pending_question_defers_until_a_fresh_goal_read(turn, card):
    panel, goal, work = turn
    lane = panel._harness_lane
    lane.pending_question = lambda: True
    regr._run_work(work)
    assert not panel.sent and not work
    assert goal.status(store.GOAL) == (auto._WAITING_USER, "", True)
    lane.pending_question = lambda: None
    card.update(storedRevision=4, status="completed", decision="complete")
    goal.reconsider()
    regr._run_work(work)
    assert not panel.sent
    assert "已完成" in goal.status(store.GOAL)[1]


@pytest.mark.parametrize('changes', [dict(goalId='goal:other'), dict(storedRevision='bad'),
                                     dict(budgetSpent=[['continuations', 1]]),
                                     dict(acceptance={'criteria': [{'id': 'report'}]})])
def test_invalid_card_has_a_visible_reason(turn, card, changes):
    panel, goal, work = turn
    card.update(changes, uncovered=['report'])
    regr._run_work(work)
    assert not panel.sent
    assert goal.status(store.GOAL) and '核对' in goal.status(store.GOAL)[1]


def test_lost_connection_after_read_waits_for_event(turn, card):
    panel, goal, work = turn
    card.update(uncovered=['report'])
    connection = panel.connection
    panel.connection = None
    regr._run_work(work)
    assert not panel.sent and not work
    assert goal.status(store.GOAL) == (auto._AWAITING_EVENT, '', True)
    panel.connection = connection
    goal.reconsider()
    regr._run_work(work)
    assert len(panel.sent) == 1
