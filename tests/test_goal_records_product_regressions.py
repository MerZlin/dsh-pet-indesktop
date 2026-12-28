import json
import logging
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QLabel, QWidget

from pet.assistant import goal_continue, harness_records as records
from pet.assistant.goal_conversation import GoalConversation
from pet.assistant.goal_page import GoalCard
from pet.assistant.turn_queue import ComposerOwner
from tests import test_assistant_goal_continue_window as store

_SCOPE = ComposerOwner(store.SESSION, store.BRANCH)


def _turn(client, goal=None, *, turn_id='turn:active', submission_id='submission:test'):
    return NS(client=client, harness_turn_id=turn_id, submission=NS(
        submission_id=submission_id, payload={'goalContinuation': {'goalId': goal}} if goal else {}))


class _Switch:
    """只有 `get` 的配置替身：`goal_switch.enabled` 读的就是这一条事实。"""

    def __init__(self, value):
        self.value = bool(value)

    def get(self, key, default=None):
        return self.value


def _finish(lane, goal, view):
    lane.turn = None
    lane.last_view = view
    goal.terminal(lane, view)


def _submit_fixture(panel):
    def submit(owner, connection, card, **kwargs):
        assert owner is panel and connection is panel.connection
        lane = panel._harness_lane
        assert lane.turn is None, 'two goal turns submitted concurrently'
        panel.sent.append((card.goal_id, card.revision, kwargs['after_turn']))
        lane.turn = _turn(panel.client, card.goal_id)
        panel.goal.turn_accepted(lane.turn)
        return True, ''
    return submit


def _run_work(work):
    fn, receive = work.pop(0)
    receive(fn(), '')
    QApplication.processEvents()


def _identity():
    return {'profileId': 'profile:p', 'instanceId': 'instance:i', 'instanceEpoch': 1,
            'backendId': 'backend:b', 'sessionId': 'session:s', 'branchId': 'branch:a'}


def test_attestation_only_offered_when_engine_facts_support_it():
    card = GoalCard.of({'goalId': 'goal:a', 'status': 'active', 'consumedTurns': 1,
                        'uncovered': ['check', 'manual'], 'completionProposals': 0,
                        'acceptance': {'criteria': [{'id': 'check', 'kind': 'check', 'required': True},
                                                    {'id': 'manual', 'kind': 'manual', 'required': True,
                                                     'turnId': 'turn:t', 'attempt': 1,
                                                     'workspaceDigest': 'sha256:' + 'a' * 64}]}})
    conversation = GoalConversation(None, attest_identity=_identity())
    conversation._page._cards = [card]
    view, = conversation.cards()
    assert not view.criteria[1].waiting_for_user
    assert not view.needs_attestation


def test_a_stale_machine_evidence_row_does_not_unlock_attestation():
    """上一修订通过的机器证据还挂在卡上，引擎仍点名它未过：不许出签认按钮。

    「机器判据过没过」只有引擎那一份答案（`acceptance.uncovered`，只含 required）。
    产品拿 `evidence` 自己推一遍会漏掉「证据属于上一修订 / 独立性对不上」，于是出
    一个引擎必然拒掉的按钮。
    """
    card = GoalCard.of({'goalId': 'goal:a', 'status': 'active', 'consumedTurns': 1,
                        'uncovered': ['check'], 'completionProposals': 1,
                        'acceptance': {'criteria': [
                            {'id': 'check', 'kind': 'check', 'required': True},
                            {'id': 'manual', 'kind': 'manual', 'required': True,
                             'turnId': 'turn:t', 'attempt': 1,
                             'workspaceDigest': 'sha256:' + 'a' * 64}]},
                        'evidence': [{'criterionId': 'check', 'passed': True,
                                      'goalRevision': 1, 'independence': 'machine',
                                      'evidenceRef': 'sha256:' + 'b' * 64}]})
    conversation = GoalConversation(None, attest_identity=_identity())
    conversation._page._cards = [card]
    view, = conversation.cards()
    assert view.criteria[0].status_text == '通过', view.criteria[0]
    assert not view.criteria[1].waiting_for_user
    assert not view.needs_attestation
    assert '机器判据' in view.criteria[1].refusal, view.criteria[1].refusal


def test_completed_basis_only_attestation_remains_visible():
    proof = {'criterionId': 'manual', 'independence': 'user_attested', 'passed': True, 'evidenceRef': 'sha256:' + 'a' * 64}
    card = GoalCard.of({'goalId': 'goal:a', 'status': 'completed', 'consumedTurns': 0,
                        'acceptance': {'criteria': [{'id': 'manual', 'kind': 'manual'}]}, 'evidence': [proof]})
    conversation = GoalConversation(None)
    conversation._page._cards = [card]
    views = conversation.cards()
    assert views and views[0].criteria[0].evidence_ref == proof['evidenceRef']
    assert '非机器验证' in views[0].criteria[0].status_text


def test_harness_schedule_rows_are_scoped_and_have_no_record_copy():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / 'harness.sqlite3'
        with closing(connect(database)) as db:
            db.execute('CREATE TABLE schedule_receipt (source_event_id, task_id, phase, profile_id, '
                       'backend_id, workspace_id, session_id, branch_id, recorded_at, status, code)')
            db.executemany('INSERT INTO schedule_receipt VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
                ('one', 'task-a', 'occurrence', 'profile:p', 'backend:b', 'workspace:w', 'session:s', 'branch:a',
                 '2026-12-08T01:00:00Z', 'executed', ''),
                ('two', 'task-b', 'occurrence', 'profile:p', 'backend:b', 'workspace:w', 'session:s', 'branch:other',
                 '2026-12-08T02:00:00Z', 'failed', 'denied'),
            ])
            db.commit()
        identity = records.SessionIdentity('profile:p', 'backend:b', 'session:s', 'branch:a')
        before = database.read_bytes()
        reader = getattr(records, 'schedule_rows', None)
        assert reader is not None, 'task records do not read schedule receipts'
        rows = reader(root, identity, 'workspace:w')
        assert [row.turn_id for row in rows] == ['schedule:one']
        assert rows[0].outcome_kind == 'done'
        assert database.read_bytes() == before and list(root.iterdir()) == [database]


if __name__ == '__main__':
    failed = []
    for name, test in list(globals().items()):
        if not name.startswith('test_'):
            continue
        try:
            test()
        except AssertionError as error:
            failed.append(name)
            print(f'FAIL {name}: {error!r}')
        else:
            print(f'PASS {name}')
    raise SystemExit(bool(failed))


def test_discovery_is_scoped_to_workspace_and_turn_before_any_limit(tmp_path):
    import json

    with closing(connect(tmp_path / 'harness.sqlite3')) as db:
        db.executescript('''
            CREATE TABLE events (event_id TEXT, turn_id TEXT, category TEXT, published_at TEXT);
            CREATE TABLE harness_goal (goal_id TEXT PRIMARY KEY, document TEXT);
            INSERT INTO events VALUES ('event:opening', 'turn:bound', 'user_intent', 'published');
        ''')
        goals = [(f'goal:a{index:04}', {'workspaceId': 'workspace:other'}) for index in range(510)]
        goals.extend([
            ('goal:bad-other', {'workspaceId': 'workspace:other', 'lastTurnId': 'turn:bound'}),
            ('goal:z-basis', {'workspaceId': 'workspace:here', 'basisEventId': 'event:opening'}),
            ('goal:z-last', {'workspaceId': 'workspace:here', 'lastTurnId': 'turn:bound'}),
            ('goal:z-unrelated', {'workspaceId': 'workspace:here', 'lastTurnId': 'turn:other'}),
        ])
        db.executemany('INSERT INTO harness_goal VALUES (?, ?)',
                       [(key, json.dumps(document)) for key, document in goals])
        db.commit()
    assert goal_continue.goals_bound_to_turn(tmp_path, 'turn:bound', workspace_id='workspace:here') == (
        'goal:z-basis', 'goal:z-last',
    )


def test_goal_discovery_survives_a_malformed_record_and_names_it(tmp_path, caplog):
    """一条记录 JSON 坏了不许让整轮发现失败：跳过它，并把是哪一条写进诊断。"""
    root = tmp_path / 'store'
    root.mkdir()
    with closing(connect(root / 'harness.sqlite3')) as db:
        db.execute(
            'CREATE TABLE harness_goal (goal_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, '
            'document TEXT NOT NULL)')
        db.execute(
            "CREATE TABLE events (event_id TEXT PRIMARY KEY, turn_id TEXT, category TEXT, "
            "published_at TEXT)")
        db.execute(
            'INSERT INTO harness_goal VALUES (?, ?, ?)',
            ('goal:a', 1, json.dumps({'workspaceId': 'workspace:a',
                                      'lastTurnId': 'turn:create'})))
        db.execute(
            'INSERT INTO harness_goal VALUES (?, ?, ?)',
            ('goal:other-workspace', 1, json.dumps({'workspaceId': 'workspace:b',
                                                    'lastTurnId': 'turn:create'})))
        db.execute(
            'INSERT INTO harness_goal VALUES (?, ?, ?)',
            ('goal:other-turn', 1, json.dumps({'workspaceId': 'workspace:a',
                                               'lastTurnId': 'turn:other'})))
        db.execute(
            'INSERT INTO harness_goal VALUES (?, ?, ?)',
            ('goal:broken', 1, '{"workspaceId":'))
        db.commit()
    with caplog.at_level(logging.WARNING):
        found = goal_continue.goals_bound_to_turn(
            str(root), 'turn:create', workspace_id='workspace:a')
    assert found == ('goal:a',), found
    assert 'goal:broken' in caplog.text, caplog.text
    assert 'JSON' in caplog.text or '解析' in caplog.text, caplog.text
