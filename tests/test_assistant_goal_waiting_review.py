"""H 新增 `waiting_review` 之后，对话里的目标条必须把它接回来（2026-12-09）。

H 的语义（`crates/pet-harness/src/goals/fold.rs`）：`goal.update(submit_review)` 收口时，
机器判据全过、只剩 `manual` 那一条 → `waiting_review`（decision `ask_user`）；机器判据
没过 → `active/continue`；一条 manual 都没有 → `completed`。所以这一档是**停止态**：
既不是可自动续作的 active，也不是 paused，更不是 completed；只有本人
`goal.attestManual` 能让它完成。

这个文件钉四件事：状态投影（看得见、说得准）、签认（真的发得出去、签认后才完成）、
非手势不发（读列表/重画不会替你按）、自动续作不回归（停在等你验收，不再买一轮）。
"""

from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QWidget

from pet.assistant import goal_autocontinue, goal_page
from pet.assistant.ai_settings_entry import attest_identity_source
from pet.assistant.goal_conversation_card import _GoalRow
from pet.assistant.harness_session import session_token
from tests.test_assistant_goal_conversation import (
    GoalConnection, Owner, _button, _texts, _wait_for_update, _model,
)

GOAL = "goal:review"
OBJECTIVE = "把财务简报交到我手上"
MANUAL = "manual:figures"
MANUAL_STATEMENT = "第 3 节数字与原表一致"
REVIEW_TURN = "turn:reviewed"
REVIEW_NEXT_ACTION = (
    "manual acceptance requires an explicit user attestation; work submitted for review"
)


class WaitingReviewConnection(GoalConnection):
    """一张 H 形状的 `waiting_review` 卡：机器判据全过、只剩 manual 那一条。"""

    def __init__(self):
        super().__init__()
        self.goals[0].update(
            goalId=GOAL,
            objective=OBJECTIVE,
            status="waiting_review",
            decision="ask_user",
            nextAction=REVIEW_NEXT_ACTION,
            completionProposals=1,
            consumedTurns=1,
            uncovered=[MANUAL],
            acceptance={"mode": "all", "criteria": [
                {"id": "check", "kind": "check", "statement": "命令通过"},
                {
                    "id": MANUAL, "kind": "manual", "statement": MANUAL_STATEMENT,
                    "turnId": REVIEW_TURN, "attempt": 2,
                    "workspaceDigest": "sha256:" + "a" * 64,
                },
            ]},
            evidence=[{
                "criterionId": "check", "passed": True, "independence": "machine",
                "evidenceRef": "sha256:" + "d" * 64,
            }],
        )

    def call(self, method, params):
        if method == "goal.attestManual":
            self.calls.append((method, params))
            goal = self.goals[0]
            goal["evidence"].append({
                "criterionId": MANUAL, "passed": True, "independence": "user_attested",
                "evidenceRef": "sha256:" + "b" * 64,
            })
            goal.update(
                status="completed", decision="complete", storedRevision=3,
                uncovered=[],
                nextAction="acceptance covered; user_attested: " + MANUAL,
            )
            return {"accepted": True, "status": "completed"}
        return super().call(method, params)

    def methods(self):
        return [name for name, _ in self.calls]


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_waiting_review_is_projected_as_waiting_for_acceptance(app):
    """改前这张卡根本不上屏（`RESUMABLE_STATUSES` 没有它），状态还会印成原始英文。"""
    connection, owner = WaitingReviewConnection(), Owner()
    model = _model(connection, owner).load()

    cards = model.cards()
    assert len(cards) == 1, "引擎等着人签认的目标必须出现在对话里"
    card = cards[0]
    assert card.status == "waiting_review"
    assert card.needs_attestation is True, "人工判据还没覆盖，签认入口必须算出来"

    row = _GoalRow(card, lambda *_: None)
    row.show()
    try:
        texts = _texts(row)
        assert texts[0] == f"待你验收：{OBJECTIVE}", texts
        assert any("工作已提交验收" in text for text in texts), texts
        assert any("签认" in text for text in texts), "卡片必须说明签认之后才会完成"
        for wrong in ("未在运行，可继续", "已暂停", "目标已完成", "waiting_review"):
            assert not any(wrong in text for text in texts), (wrong, texts)
        assert "waiting_review" not in card.status_text
    finally:
        row.close()


def test_the_status_table_stays_a_closed_set_matching_rust():
    card = goal_page.GoalCard.of({
        "goalId": GOAL, "objective": OBJECTIVE, "status": "waiting_review",
        "decision": "ask_user", "nextAction": REVIEW_NEXT_ACTION,
    })
    assert card.status_text() == "待你验收"
    assert set(goal_page.STATUS_LABELS) == {
        "active", "paused", "waiting_user", "waiting_review", "blocked",
        "completed", "cancelled",
    }, "状态表与 Rust `GoalStatus` 是闭集对应，不许少一档"


def test_reading_and_redrawing_never_attests_for_the_user(app):
    """非手势不发：读列表、重画、刷新都不许代按「签认」。"""
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = WaitingReviewConnection(), Owner()
    widget = GoalConversationCard(
        lambda: connection, lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        _wait_for_update(widget, widget.refresh)
        assert connection.methods().count("goal.list") == 2
        assert "goal.attestManual" not in connection.methods()
        assert "goal.resume" not in connection.methods()
        assert "goal.pause" not in connection.methods()
        assert any(text.startswith(f"待你验收：{OBJECTIVE}") for text in _texts(widget))
        assert not any(text.startswith("目标已完成：") for text in _texts(widget))
    finally:
        widget.close()


def test_a_real_click_sends_the_attestation_and_only_then_is_the_goal_completed(app):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = WaitingReviewConnection(), Owner()
    widget = GoalConversationCard(
        lambda: connection, lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        widget.show()
        note = widget.findChild(QLineEdit)
        assert note is not None and note.isVisible(), "待验收的卡片要直接摆出签认入口"
        note.setText("第 3 节我逐行核过")
        _wait_for_update(widget, _button(widget, "签认").click)

        sent = [params for name, params in connection.calls if name == "goal.attestManual"]
        assert len(sent) == 1, "一次真实点击只发一次 goal.attestManual"
        params = sent[0]
        assert params["goalId"] == GOAL
        assert params["criterionId"] == MANUAL
        assert params["attempt"] == 2
        assert params["workspaceDigest"] == "sha256:" + "a" * 64
        assert params["identity"]["turnId"] == REVIEW_TURN, "回合取判据行那一个"
        assert params["identity"]["sessionId"] == session_token(owner.session)
        assert params["confirmationText"] == "第 3 节我逐行核过"

        texts = _texts(widget)
        assert any(text.startswith(f"目标已完成：{OBJECTIVE}") for text in texts), texts
        assert any("你已核对" in text for text in texts), texts
        assert connection.methods().count("goal.attestManual") == 1, "记下之后不许重发"
    finally:
        widget.close()


def test_attestation_is_still_offered_when_the_record_lags_on_completion_proposals():
    """`waiting_review` 本身就是引擎的「已提交验收」，不能再被提案闸挡回去。"""
    listing = {
        "kind": "goal.list", "goals": [{
            "goalId": GOAL, "revision": 4, "storedRevision": 4, "objective": OBJECTIVE,
            "status": "waiting_review", "decision": "ask_user",
            "nextAction": REVIEW_NEXT_ACTION,
            "completionProposals": 0, "consumedTurns": 1,
            "workspaceDigest": "sha256:" + "a" * 64,
            "uncovered": [MANUAL],
            "acceptance": {"mode": "all", "criteria": [{
                "id": MANUAL, "kind": "manual", "statement": MANUAL_STATEMENT,
                "required": True, "attempt": 2, "turnId": REVIEW_TURN,
                "workspaceDigest": "sha256:" + "a" * 64,
            }]},
            "evidence": [],
        }],
    }

    class Connection:
        def call(self, method, params=None):
            assert method == "goal.list"
            return listing

    page = goal_page.GoalPage(
        Connection(), attest_identity={
            "profileId": "profile:test", "instanceId": "instance:test",
            "backendId": "backend:local-harness", "sessionId": "session:current",
            "branchId": "branch:main", "instanceEpoch": 1,
        }).load()
    target, = page.attest_targets(GOAL)
    assert target.can_attest is True, (
        "引擎已经说「工作已提交验收」，缺提案数不是拒绝签认的理由："
        f"现在缺 {target.missing}"
    )


def _autocontinue_panel():
    panel = QWidget()
    panel.config = SimpleNamespace(get=lambda *args, **kwargs: True)
    panel.goal_conversation_card = SimpleNamespace(refresh=lambda: None)
    panel._busy = False
    panel.preparing_attachments = lambda: False
    panel.queue_count = lambda: 0
    client = SimpleNamespace(failure=None, call=lambda *args, **kwargs: {})
    panel._harness_lane = SimpleNamespace(
        _assistant=SimpleNamespace(_client=client))
    panel.show()
    return panel, client


def test_waiting_review_does_not_buy_another_automatic_turn(app, monkeypatch):
    """停在等你验收：不是 active，就不许再开一轮。"""
    panel, client = _autocontinue_panel()
    controller = goal_autocontinue.GoalAutocontinue(panel)
    submitted = []
    monkeypatch.setattr(
        goal_autocontinue, "submit",
        lambda *args, **kwargs: (submitted.append(args) or (True, "")))
    view = SimpleNamespace(
        session_id='session:review', branch_id='branch:main',
        terminal_state="completed", is_terminal=True, body="已提交验收。",
        quiescence={"executionQuiescent": True, "sideEffectUnknown": False},
        pending_approvals=(),
    )
    lane = SimpleNamespace(
        last_view=view, turn=None, composer_owner=lambda: goal_autocontinue._scope(view),
        _view_belongs_elsewhere=lambda _view: False,
        pending_question=lambda: False,
    )
    lane._assistant = panel._harness_lane._assistant
    panel._harness_lane = lane
    reply = {
        "goalId": GOAL, "objective": OBJECTIVE, "status": "waiting_review",
        "decision": "ask_user", "nextAction": REVIEW_NEXT_ACTION,
        "completionProposals": 1, "consumedTurns": 1, "uncovered": [MANUAL],
        "budget": {"maxContinuations": 5},
        "budgetSpent": {"continuations": 1},
        "acceptance": {"mode": "all", "criteria": [{
            "id": MANUAL, "kind": "manual", "statement": MANUAL_STATEMENT,
            "required": True, "attempt": 2, "turnId": REVIEW_TURN,
        }]},
        "evidence": [],
    }
    try:
        controller._advance_one((GOAL, lane, view, client, 1, REVIEW_TURN), reply, None)
        assert submitted == [], "等待验收的目标不许被自动续作再买一轮"
        assert controller.status(GOAL) == ('', goal_autocontinue._STATUS_STOP['waiting_review'], False)
    finally:
        controller.deleteLater()
        panel.close()


def test_the_review_sentence_never_borrows_the_paused_or_done_words(app):
    """措辞：待验收说「待你验收 / 工作已提交验收」，不说暂停、不说已完成。"""
    connection, owner = WaitingReviewConnection(), Owner()
    card = _model(connection, owner).load().cards()[0]
    row = _GoalRow(card, lambda *_: None)
    row.show()
    try:
        texts = " ".join(_texts(row))
        assert "暂停" not in texts
        assert "已完成" not in texts
        assert not any(
            button.text() in {"重试", "已完成"} for button in row.findChildren(QPushButton))
    finally:
        row.close()
