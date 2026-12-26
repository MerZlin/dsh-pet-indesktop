import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from pet.assistant.goal_conversation_card import _GoalRow
from tests.test_assistant_goal_conversation import GoalConnection, Owner, _model, _texts


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def rev7(tmp_path):
    source = Path(__file__).resolve().parents[1] / (
        '.scratch/goal-fullchain/20261202-091507/runtime/harness-store/harness.sqlite3')
    if not source.is_file():
        pytest.skip('local full-chain review store unavailable')
    database = tmp_path / source.name
    shutil.copyfile(source, database)
    wal = source.with_name(source.name + '-wal')
    if wal.is_file():
        shutil.copyfile(wal, database.with_name(wal.name))
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        goal_id, revision, document = db.execute(
            'SELECT goal_id, revision, document FROM harness_goal WHERE revision=7'
        ).fetchone()
        events = db.execute(
            'SELECT revision, document FROM harness_goal_events WHERE goal_id=? ORDER BY revision',
            (goal_id,),
        ).fetchall()
    record = json.loads(document)
    assert [r for r, d in events if any(
        e['independence'] == 'user_attested' and e['passed'] is True
        for e in json.loads(d)['evidence'])] == [2, 3, 4, 5, 6]
    assert record['evidence'][0]['passed'] is False
    assert 'manual acceptance is user_attested only' in record['nextAction']
    assert record.get('waitingReason') is None
    # Project the durable snapshot into the goal.list wire shape. No fake history field.
    payload = {**record, 'storedRevision': revision, 'decision': record['lastDecision'],
               'consumedTurns': len(record['consumedTurns'])}
    payload['workspaceDigest'] = record['lastArtifactDigest']
    for criterion in payload['acceptance']['criteria']:
        criterion.update(attempt=record['evidence'][0]['attempt'], turnId=record['lastTurnId'])
    connection = GoalConnection()
    connection.store_root = str(tmp_path)
    connection.goals = [payload]
    return connection


@contextmanager
def _row(connection, *, expanded=True):
    goal, = _model(connection, Owner()).load().cards()
    row = _GoalRow(goal, lambda *_: None, expanded=expanded)
    row.show()
    try:
        yield row, goal
    finally:
        row.close()


def test_an_automatic_turn_is_not_rendered_as_a_user_message_without_receipts():
    """自动续作的重开显示先认引擎事实，不只看本地 sidecar（审计 P3）。

    改前 `_render_turn` 只用 `goal_action_history.is_continuation(turn_id)`（本地
    `goal-actions/*.json`）。换机器 / 清配置之后那份文件不在，注入的续作提示词就会以
    **用户消息**上屏。引擎已经在那一轮上留了 durable 证据（`automatic_goal_number`，
    由 acceptances + `goal-start` 事件核过），这一条必须优先。
    """
    from pet.assistant.harness_history_ui import shows_user_text

    class Receipts:
        def __init__(self, known=()):
            self.known = set(known)

        def is_continuation(self, turn_id):
            return turn_id in self.known

    auto = SimpleNamespace(turn_id="turn:auto-1", automatic_goal_number=2,
                           user_text="模型拟定的目标：…")
    manual = SimpleNamespace(turn_id="turn:manual-1", automatic_goal_number=0,
                             user_text="模型拟定的目标：…")
    user = SimpleNamespace(turn_id="turn:user-1", automatic_goal_number=0, user_text="你好")

    assert shows_user_text(auto, Receipts()) is False, "没有本地收据时把续作提示词当用户消息"
    assert shows_user_text(auto, Receipts({"turn:auto-1"})) is False
    assert shows_user_text(manual, Receipts({"turn:manual-1"})) is False
    assert shows_user_text(manual, Receipts()) is True, "手动「继续」仍只认本地收据（既有设计）"
    assert shows_user_text(user, Receipts()) is True


def test_rev7_reason_is_localized_on_the_real_row(app, rev7):
    """rev7 那条真记录：先如实说"还不能签认"，提案到了才给「等你核对」。

    这份快照 `consumedTurns=1` 而 `completionProposals=0`——引擎的签认闸（
    `goals/service.rs` 的 "the model has not proposed completion"）正是**拒绝**这一档：
    人工核对不能替模型把活干完。所以卡片这时不许摆一个必被拒的签认入口，要说出缺什么；
    等提案到了，才回到「等你核对」。
    """
    raw = rev7.goals[0]['nextAction']
    with _row(rev7) as (row, _goal):
        texts = _texts(row)
        assert texts[0] == '等你回答：' + rev7.goals[0]['objective'], texts
        assert not any(text == '签认' for text in
                       [button.text() for button in row.findChildren(QPushButton)]), texts
        assert any('助手还没有交付可供签认的结果' in line for line in texts), texts
    rev7.goals[0]['completionProposals'] = 1
    rev7.goals[0]['completion_proposals'] = 1
    for waiting_reason in (None, raw, 'unrecognized engine detail'):
        rev7.goals[0]['waitingReason'] = waiting_reason
        with _row(rev7) as (row, goal):
            texts = _texts(row)
            assert texts[0] == '等你核对：' + rev7.goals[0]['objective']
            assert not any(raw in line or 'unrecognized engine detail' in line for line in texts)
            if waiting_reason == 'unrecognized engine detail':
                assert '目标暂时无法推进，请查看详情。' in texts
                assert any(waiting_reason in label.toolTip() for label in row.findChildren(QLabel))
            else:
                assert any('人工核对' in line for line in texts)
            assert goal.criteria[0].statement == rev7.goals[0]['acceptance']['criteria'][0]['statement']
    rev7.goals[0].update(waitingReason=None, nextAction='internal_next_action')
    with _row(rev7) as (row, _):
        assert '目标暂时无法推进，请查看详情。' in _texts(row)
        assert not any('internal_next_action' in line for line in _texts(row))
    rev7.goals[0].update(objective=raw, waitingReason='unrecognized engine detail')
    rev7.goals[0]['acceptance']['criteria'][0]['statement'] = '<' + raw + '>'
    with _row(rev7) as (row, _):
        assert _texts(row)[0] == '等你核对：' + raw
        assert any(line.startswith(f'[manual] <{raw}> · ') for line in _texts(row))


def test_rev7_reattestation_comes_from_prior_durable_event(app, rev7):
    # 同上：提案没到之前卡片不给签认入口，这一条问的是"上一次核对留在记录里"那件事，
    # 所以先把提案补上，让判据回到"等你核对"。
    rev7.goals[0]['completionProposals'] = 1
    rev7.goals[0]['completion_proposals'] = 1
    with _row(rev7) as (row, goal):
        texts = _texts(row)
        assert any('上次核对已留在记录里' in line and '需要重新核对' in line for line in texts)
        assert not any('你已核对' in line for line in texts)
        assert any(line.startswith('[manual] ') and '未核对' in line for line in texts)
        assert goal.criteria[0].previous_attested
    del rev7.store_root
    with _row(rev7) as (row, _):
        assert not any('上次核对已留在记录里' in line for line in _texts(row))


def test_continue_hint_tracks_the_rendered_button_in_every_status(app):
    connection = GoalConnection()
    for status in ('active', 'paused', 'waiting_user', 'waiting_review', 'blocked', 'completed'):
        connection.goals[0].update(status=status, consumedTurns=1)
        # Use the same row constructor for completed even before the visibility fix.
        model = _model(connection, Owner()).load()
        goal = model._project(model._page.cards()[0])
        row = _GoalRow(goal, lambda *_: None, expanded=True)
        row.show()
        try:
            texts = _texts(row)
            has_button = any(b.isVisible() and b.text() == '继续' for b in row.findChildren(QPushButton))
            assert has_button == (status in {'active', 'paused', 'waiting_user',
                                                  'waiting_review', 'blocked'})
            assert any('目标属于当前工作区，不专属某条对话。' in line for line in texts)
            assert any('点「继续」' in line for line in texts) == has_button, status
        finally:
            row.close()


@pytest.mark.parametrize('expanded', [False, True], ids=['collapsed', 'expanded'])
@pytest.mark.parametrize('status', ['active', 'paused', 'waiting_user', 'waiting_review',
                                    'blocked', 'completed'])
def test_continue_and_pause_are_reachable_without_expanding_the_criteria(app, status, expanded):
    """审计 P：卡上一直写着「点「继续」…」，按钮却只在折叠的判据区里（改前 164-169 行）。

    判据区默认是收着的（`ActivitySection.__init__` 里 `hide()`），而那句文案挂在卡的
    主布局上——于是默认态下用户读到"点「继续」"却找不到「继续」，只能先猜「展开判据」
    里装了动作。动作属于这张卡的主干，判据才是明细：两个按钮摆在主布局里，**不**靠展开
    或 hover 才出现；文案跟着按钮走（按钮不在，文案也不许出现）。
    """
    connection = GoalConnection()
    connection.goals[0].update(status=status, consumedTurns=1)
    model = _model(connection, Owner()).load()
    goal = model._project(model._page.cards()[0])
    resumable = status in {'active', 'paused', 'waiting_user', 'waiting_review', 'blocked'}
    row = _GoalRow(goal, lambda *_: None, expanded=expanded)
    row.show()
    try:
        buttons = {button.text(): button for button in row.findChildren(QPushButton)}
        resume = buttons.get('继续')
        visible = resume is not None and resume.isVisible()
        assert visible == resumable, f'{status}/{expanded}：「继续」该在时就得看得见'
        if resumable:
            assert resume.isVisible(), '默认折叠态下必须先看见「继续」，而不是先展开判据'
        hints = [line for line in _texts(row) if line.startswith('点「继续」')]
        assert bool(hints) == visible, (
            f'{status}/{expanded}：卡片说了 {hints}，而「继续」可见={visible}'
            '——文案指着一个看不见的按钮')
        pause = buttons.get('暂停')
        pause_expected = status not in {'paused', 'completed'}
        assert (pause is not None and pause.isVisible()) == pause_expected, status
    finally:
        row.close()


def test_completed_continuation_survives_a_new_projection(app):
    connection, owner = GoalConnection(), Owner()
    first = _model(connection, owner).load()
    assert first.cards()[0].status == 'waiting_user'
    connection.goals[0].update(status='completed', consumedTurns=1)
    completed = _model(connection, owner).load()
    goal, = completed.cards()
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    try:
        assert _texts(row)[0] == '目标已完成：' + connection.goals[0]['objective']
        assert not any(b.text() in {'继续', '暂停'} for b in row.findChildren(QPushButton))
    finally:
        row.close()
    reopened = _model(connection, Owner()).load()
    assert reopened.cards()[0].status == 'completed'
