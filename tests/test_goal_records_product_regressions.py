import json
import logging
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QLabel, QWidget

from pet.assistant import goal_autocontinue as auto, goal_continue, harness_records as records
from pet.assistant.goal_conversation import GoalConversation
from pet.assistant.goal_page import GoalCard
from pet.assistant.turn_queue import ComposerOwner
from tests import test_assistant_goal_continue_window as store

_SCOPE = ComposerOwner(store.SESSION, store.BRANCH)


def _view(turn, *, tools=()):
    return NS(session_id=_SCOPE.session_id, branch_id=_SCOPE.branch_id,
              terminal_turn_id=turn, terminal_state=auto.TERMINAL_COMPLETED,
              is_terminal=True, quiescence={'executionQuiescent': True}, tools_all=tools)


def _turn(client, goal=None, *, turn_id='turn:active', submission_id='submission:test'):
    return NS(client=client, harness_turn_id=turn_id, submission=NS(
        submission_id=submission_id, payload={'goalContinuation': {'goalId': goal}} if goal else {}))


class _Switch:
    """只有 `get` 的配置替身：`goal_switch.enabled` 读的就是这一条事实。"""

    def __init__(self, value):
        self.value = bool(value)

    def get(self, key, default=None):
        return self.value


class _Panel(QWidget):
    _busy = False

    def __init__(self, config=None):
        super().__init__()
        self.config = config
        self.goal_conversation_card = NS(refresh=lambda: None)
        self.cancelled = []
        self._harness_lane = NS(turn=None, last_view=None, pending_question=lambda: None,
                                composer_owner=lambda: _SCOPE,
                                _view_belongs_elsewhere=lambda view: False, cancel=self._cancel)
        self.goal = auto.GoalAutocontinue(self)
        self.connection = NS(client=lambda: self.client, store_root='fixture')
        self.client = NS(call=self._read)
        self._harness_lane.assistant = lambda: NS(_client=self.client)
        self.sent = []

    def _read(self, method, params):
        assert method == 'goal.read'
        return {'goalId': params['goalId'], 'storedRevision': 3, 'status': 'active',
                'decision': 'continue', 'uncovered': ['check']}

    def _cancel(self, *, expected_turn=None):
        self.cancelled.append(expected_turn)
        return True

    def stop_message(self):
        self.cancelled.append('global')
        self.goal.user_stop()

    def queue_count(self):
        return 0

    def preparing_attachments(self):
        return False


def _scenario(config=None):
    app = QApplication.instance() or QApplication([])
    panel = _Panel(config=config)
    panel.show()
    return app, panel, panel.goal, panel._harness_lane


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


def test_discovery_survives_user_turn_admission():
    app, panel, goal, lane = _scenario()
    work = []
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'goals_bound_to_turn', side_effect=lambda _root, t, **_scope: ('goal:a',) if t == 'turn:create' else ()), \
            patch.object(auto, 'run_action', side_effect=lambda fn, receive: work.append((fn, receive))), \
            patch.object(auto, 'submit', side_effect=_submit_fixture(panel)):
        _finish(lane, goal, _view('turn:create'))
        lane.turn = _turn(panel.client)
        goal.turn_accepted(lane.turn)
        _run_work(work)
        assert goal.status('goal:a') == (auto._WAITING_USER, '', True)
        assert not panel.sent
        _finish(lane, goal, _view('turn:user'))
        while work and not panel.sent:
            _run_work(work)
        assert panel.sent == [('goal:a', 3, 'turn:create')]
    panel.close()
    app.processEvents()


def test_two_discovered_goals_are_serialized():
    app, panel, goal, lane = _scenario()
    work = []
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'goals_bound_to_turn', return_value=('goal:a', 'goal:b')), \
            patch.object(auto, 'run_action', side_effect=lambda fn, receive: work.append((fn, receive))), \
            patch.object(auto, 'submit', side_effect=_submit_fixture(panel)):
        _finish(lane, goal, _view('turn:create'))
        _run_work(work)
        assert work, 'multi-goal discovery stopped instead of reading one goal'
        _run_work(work)
        assert panel.sent == [('goal:a', 3, 'turn:create')]
        failed = _view('turn:active')
        failed.terminal_state = auto.TERMINAL_FAILED
        _finish(lane, goal, failed)
        _run_work(work)
        assert panel.sent == [('goal:a', 3, 'turn:create'), ('goal:b', 3, 'turn:create')]
    panel.close()
    app.processEvents()


def test_update_uses_current_goal_revision_and_its_own_basis():
    app, panel, goal, lane = _scenario()
    work = []
    captured = []
    panel.goal_action_history = NS()
    lane.send_text = lambda body, **kw: captured.append((body, kw)) or True
    old = _view('turn:basis')
    old.body = '原目标进展'
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'goals_bound_to_turn', return_value=()), \
            patch.object(auto, 'goal_ids_in_tool_results', return_value=('goal:a',)), \
            patch.object(auto, 'run_action', side_effect=lambda fn, receive: work.append((fn, receive))), \
            patch.object(goal_continue, '_previous_view', return_value=old) as previous, \
            patch.object(goal_continue, 'continuation_text', return_value=''):
        _finish(lane, goal, _view('turn:update', tools=(NS(tool_name='goal.update', output_ref={'digest': 'x'}),)))
        while work:
            _run_work(work)
        assert captured, 'goal.update turn was wrongly used as the required basis'
        body, wire = captured[0]
        assert '原目标进展' in body
        assert wire['goal_continuation'] == {'goalId': 'goal:a', 'expectedRevision': 3}
        assert previous.call_args.args[1].revision == 3
    panel.close()
    app.processEvents()


def test_stopping_running_goal_only_cancels_its_own_turn():
    app, panel, goal, lane = _scenario()
    lane.turn = _turn(panel.client, 'goal:a')
    goal.turn_accepted(lane.turn)
    goal._defer('goal:b', 'turn:create', 0)
    goal.stop_goal('goal:a')
    assert panel.cancelled == [lane.turn]
    assert 'goal:b' in goal._deferred
    lane.turn = another = _turn(panel.client)
    goal.stop_goal('goal:a')
    assert panel.cancelled == [goal._active[1]] and another not in panel.cancelled
    panel.close()
    app.processEvents()


def test_a_goal_rewritten_by_the_interjecting_turn_still_continues():
    """用户插话那一轮用 `goal.update` 把目标改回来：按当前记录续，不是永久停。

    改前：决定被搁下时抄了一份当时读到的 revision（3），用户那一轮把记录推到 4，
    重读后 `goal.revision != 抄下来的那个` 就当场判「目标在中断期间被改过」并停掉——
    而那正是「旧目标恢复」这条路。现在只有一个基准：这次读回来的卡。
    """
    app, panel, goal, lane = _scenario()
    work = []

    def read(method, params):
        assert method == 'goal.read'
        # 用户那一轮已经把这条记录推到 4（`goal.update` 恢复 active）。
        return {'goalId': params['goalId'], 'storedRevision': 4, 'status': 'active',
                'decision': 'continue', 'uncovered': ['check']}

    panel.client.call = read
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'goals_bound_to_turn', return_value=()), \
            patch.object(auto, 'goal_ids_in_tool_results', return_value=()), \
            patch.object(auto, 'run_action', side_effect=lambda fn, receive: work.append((fn, receive))), \
            patch.object(auto, 'submit', side_effect=_submit_fixture(panel)):
        view = _view('turn:create')
        lane.last_view = view
        lane.turn = _turn(panel.client)          # 用户那一轮正占着回合
        goal._advance_one(('goal:a', lane, view, panel.client, 0, 'turn:create'),
                          {'goalId': 'goal:a', 'storedRevision': 3, 'status': 'active',
                           'decision': 'continue', 'uncovered': ['check']}, None)
        assert goal._deferred == {'goal:a': ('turn:create', 0, _SCOPE)}, goal._deferred
        assert goal.status('goal:a') == (auto._WAITING_USER, '', True)
        _finish(lane, goal, _view('turn:user'))  # 用户那一轮收口（记录已被推到 4）
        while work and not panel.sent:
            _run_work(work)
        assert panel.sent == [('goal:a', 4, 'turn:create')], panel.sent
        assert goal.status('goal:a') is not None
        assert not goal._stop_reasons.get('goal:a'), goal._stop_reasons
    panel.close()
    app.processEvents()


def test_a_fault_does_not_latch_the_active_turn():
    """断线之后引擎丢下这一轮：终态永远不来，控制器不许因此永久闩住。"""
    app, panel, goal, lane = _scenario()
    turn = _turn(panel.client, 'goal:a')
    lane.turn = turn
    goal.turn_accepted(turn)
    goal.fault()
    assert goal.status('goal:a') == (auto._IN_TURN, '', True)
    lane.turn = None                              # 引擎已经不认这一轮
    goal._resume(goal._next_event_seq())
    assert goal._active is None, '断线之后那个闩永远不释放'
    assert goal.status('goal:a') is None
    panel.close()
    app.processEvents()


def _hold_marker(goal, lane, panel, goal_id):
    """把一条目标按真实形成路径（续作回合收口）放进 `_deferred`。"""
    goal.turn_accepted(_turn(panel.client, goal_id, turn_id=f'turn:{goal_id}'))
    _finish(lane, goal, _view(f'turn:{goal_id}'))


def test_switch_off_keeps_the_waiting_marker_without_claiming_the_window():
    """开关关着：不发起自动回合，但等着的记号不丢，也不许写「窗口恢复后继续」。"""
    app, panel, goal, lane = _scenario(config=_Switch(False))
    with patch.object(auto, 'goal_connection', return_value=panel.connection):
        _hold_marker(goal, lane, panel, 'goal:a')
        assert goal._deferred == {'goal:a': ('turn:goal:a', 0, _SCOPE)}, goal._deferred
        assert goal.parked_state('goal:a') == '', '开关关着不是「窗口恢复后继续」'
        assert goal.status('goal:a') is None
        goal.reconsider()                  # 开关仍关着：这一拍是空操作
        assert goal._deferred == {'goal:a': ('turn:goal:a', 0, _SCOPE)}, '关着的开关把记号读掉了'
    panel.close()
    app.processEvents()


def test_reconsider_continues_from_engine_facts_after_the_switch_is_back_on():
    """重新打开开关：等着的目标按引擎当前事实重读后继续，不是重放旧提交。"""
    app, panel, goal, lane = _scenario(config=_Switch(False))
    work, sent = [], []
    with patch.object(auto, 'goal_connection', return_value=panel.connection),             patch.object(auto, 'run_action', side_effect=lambda fn, recv: work.append((fn, recv))),             patch.object(auto, 'submit', side_effect=lambda owner, connection, card, **kw:
                         (sent.append((card.goal_id, card.revision, kw.get('after_turn')))
                          or (True, ''))):
        _hold_marker(goal, lane, panel, 'goal:a')
        assert goal._deferred == {'goal:a': ('turn:goal:a', 0, _SCOPE)}, goal._deferred
        panel.config = _Switch(True)
        goal.reconsider()
        goal.reconsider()          # 同一次开启事件重复到达：`_pending` 闸住，不重复排队
        while work and not sent:
            _run_work(work)
        goal.reconsider()          # 提交之后再来一次：没有队列就不重放旧提交
        while work and not sent:
            _run_work(work)
    assert sent == [('goal:a', 3, 'turn:goal:a')], sent
    assert goal._deferred == {}
    panel.close()
    app.processEvents()


def test_reconsider_drains_multiple_goals_and_never_revives_paused_or_cancelled():
    """多目标：重新开启后逐个按引擎事实处理，暂停/取消的那条不许被顺手复活。"""
    app, panel, goal, lane = _scenario(config=_Switch(False))

    def read(method, params):
        assert method == 'goal.read'
        if params['goalId'] == 'goal:b':
            return {'goalId': 'goal:b', 'storedRevision': 4, 'status': 'paused',
                    'decision': 'pause', 'uncovered': ['check'],
                    'nextAction': 'paused by the user; resume when you want it to continue'}
        if params['goalId'] == 'goal:c':
            return {'goalId': 'goal:c', 'storedRevision': 5, 'status': 'cancelled',
                    'decision': 'pause', 'uncovered': ['check']}
        return {'goalId': 'goal:a', 'storedRevision': 3, 'status': 'active',
                'decision': 'continue', 'uncovered': ['check']}

    work, sent = [], []
    with patch.object(auto, 'goal_connection', return_value=panel.connection),             patch.object(auto, 'run_action', side_effect=lambda fn, recv: work.append((fn, recv))),             patch.object(auto, 'submit', side_effect=lambda owner, connection, card, **kw:
                         (sent.append((card.goal_id, card.revision, kw.get('after_turn')))
                          or (True, ''))):
        for goal_id in ('goal:a', 'goal:b', 'goal:c'):
            _hold_marker(goal, lane, panel, goal_id)
        assert set(goal._deferred) == {'goal:a', 'goal:b', 'goal:c'}, goal._deferred
        panel.client.call = read
        panel.config = _Switch(True)
        goal.reconsider()
        for _ in range(10):
            while work:
                _run_work(work)
            QApplication.processEvents()
            if not goal._deferred:
                break
    assert sent == [('goal:a', 3, 'turn:goal:a')], sent
    assert goal._deferred == {}, '重新开启后不许留下没人处理的记号'
    panel.close()
    app.processEvents()


def test_overflow_is_visible_and_rechecks_current_records_in_order():
    from pet.assistant.goal_conversation import ConversationGoal
    from pet.assistant.goal_conversation_card import _GoalRow

    app, panel, goal, lane = _scenario(config=_Switch(False))
    ids = [f'goal:{index}' for index in range(auto._DEFERRED_GOALS + 4)]
    first_overflow, latest, paused, cancelled = ids[-4:]
    work, reads, sent = [], [], []

    def read(method, params):
        assert method == 'goal.read'
        goal_id = params['goalId']
        reads.append(goal_id)
        status = {paused: 'paused', cancelled: 'cancelled'}.get(goal_id, 'active')
        return {'goalId': goal_id, 'storedRevision': 5, 'status': status,
                'decision': 'continue', 'uncovered': ['check']}

    def submit(owner, connection, card, *, automatic_number, after_turn):
        sent.append((card.goal_id, card.revision, automatic_number, after_turn))
        return True, ''

    panel.client.call = read
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'run_action', side_effect=lambda fn, recv: work.append((fn, recv))), \
            patch.object(auto, 'submit', side_effect=submit):
        for goal_id in ids:
            _hold_marker(goal, lane, panel, goal_id)
        assert list(goal._deferred) == ids[:auto._DEFERRED_GOALS]
        goal._defer(latest, 'turn:updated', 2)
        card = ConversationGoal(first_overflow, '溢出目标', '', 0, 0, 'active', '', '', '', ())
        row = _GoalRow(card, lambda *_: None, automatic=goal.status(first_overflow),
                       waiting=goal.parked_state(first_overflow), parent=panel)
        row.show()
        assert row.caption_label.isVisible()
        assert '队列已满' in row.caption_label.text()
        assert reads == []
        panel.config.value = True
        goal.reconsider()
        goal.reconsider()
        while work:
            _run_work(work)
        goal.reconsider()
        while work:
            _run_work(work)
    assert reads == ids
    assert [item[0] for item in sent] == ids[:-2]
    assert sent[0] == (ids[0], 5, 1, f'turn:{ids[0]}')
    assert sent[-1] == (latest, 5, 3, 'turn:updated')
    assert goal.status(first_overflow) is None
    panel.close()
    app.processEvents()


def test_full_overflow_preserves_queued_goals_and_reports_refusal():
    app, panel, goal, _lane = _scenario(config=_Switch(False))
    problems = {}
    panel._set_problem = lambda key, text, *, detail: problems.update({key: (text, detail)})
    bound = auto._DEFERRED_GOALS + auto._OVERFLOW_GOALS
    for index in range(bound + 3):
        goal._defer(f'goal:{index}', 'turn:create', 0)
    assert list(goal._deferred) == [f'goal:{index}' for index in range(auto._DEFERRED_GOALS)]
    assert list(goal._overflow) == [f'goal:{index}' for index in range(auto._DEFERRED_GOALS, bound)]
    text, detail = problems[auto.PROBLEM_QUEUE_CAPACITY]
    assert '候补已满' in text and '点「继续」' in text
    assert detail.endswith(f'goal:{bound + 2}')
    panel.close()
    app.processEvents()


def test_stop_clears_overflow_and_keeps_a_visible_reason():
    app, panel, goal, lane = _scenario(config=_Switch(False))
    with patch.object(auto, 'goal_connection', return_value=panel.connection):
        ids = [f'goal:{index}' for index in range(auto._DEFERRED_GOALS + 2)]
        for goal_id in ids:
            _hold_marker(goal, lane, panel, goal_id)
        goal.pause_goal(ids[-1])
        assert goal.status(ids[-1]) == ('', auto._USER_STOPPED, False)
        goal.user_stop()
        assert all(goal.status(goal_id) == ('', auto._USER_STOPPED, False) for goal_id in ids)
    panel.close()
    app.processEvents()


def test_stopping_one_goal_does_not_claim_an_interruption():
    """按「叫停自动续作」不是中断：那句话不许照抄回合被取消时的那句。"""
    app, panel, goal, lane = _scenario()
    goal._defer('goal:b', 'turn:create', 0)
    goal.stop_goal('goal:b')
    state, reason, can_stop = goal.status('goal:b')
    assert reason == auto._USER_STOPPED, reason
    assert auto._INTERRUPTED not in reason
    assert state == '' and can_stop is False
    goal.user_stop()
    assert goal.status('goal:b')[1] == auto._USER_STOPPED
    panel.close()
    app.processEvents()


def test_the_goal_card_names_the_wait_instead_of_claiming_idle():
    """等待中标题写「等你的这一轮结束后再继续」，不再同时挂一句「未在运行，可继续」。"""
    from pet.assistant.goal_conversation_card import _GoalRow

    app = QApplication.instance() or QApplication([])
    view = NS(goal_id='goal:a', status='active', objective='把报表做完', status_text='active',
              progress_text='续作 1/不限', waiting_reason='', criteria=(),
              needs_attestation=False, exhausted_limits=())
    row = _GoalRow(view, lambda *args: None,
                   automatic=(auto._WAITING_USER, '', True), waiting=auto._WAITING_USER)
    row.show()
    try:
        texts = [label.text() for label in row.findChildren(QLabel) if label.isVisible()]
        assert any(text.startswith(f'{auto._WAITING_USER}：') for text in texts), texts
        assert not any(text.startswith('未在运行，可继续：') for text in texts), texts
        assert texts.count(auto._WAITING_USER) == 0, '同一句等待原因写了两遍'
    finally:
        row.close()
    idle = _GoalRow(view, lambda *args: None, automatic=(auto._SLOT_TAKEN, '', True))
    idle.show()
    try:
        texts = [label.text() for label in idle.findChildren(QLabel) if label.isVisible()]
        assert any(text.startswith('未在运行，可继续：') for text in texts), texts
        assert any(text == auto._SLOT_TAKEN for text in texts), texts
    finally:
        idle.close()
    app.processEvents()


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


def test_tool_binding_failure_is_kept_for_next_turn_without_busy_retry():
    app, panel, goal, lane = _scenario()
    work, calls = [], []

    def read_blob(digest):
        calls.append(digest)
        return 'broken json' if len(calls) == 1 else '{"goalId":"goal:a"}'

    panel.client.read_blob_text = read_blob
    notices = {}
    panel._set_problem = lambda key, text, *, detail: notices.update({key: detail})
    panel._clear_problem = lambda key: notices.pop(key, None)
    with patch.object(auto, 'goal_connection', return_value=panel.connection), \
            patch.object(auto, 'goals_bound_to_turn', return_value=()), \
            patch.object(auto, 'run_action', side_effect=lambda fn, receive: work.append((fn, receive))), \
            patch.object(auto, 'submit', side_effect=_submit_fixture(panel)):
        tools = (NS(tool_name='goal.update', output_ref={'digest': 'blob:a'}),)
        _finish(lane, goal, _view('turn:update', tools=tools))
        fn, receive = work.pop(0)
        try:
            result, error = fn(), ''
        except ValueError as exc:
            result, error = None, str(exc)
        receive(result, error)
        app.processEvents()
        assert 'turn:update' in notices[auto.PROBLEM_BINDING]
        assert not work and calls == ['blob:a']
        _finish(lane, goal, _view('turn:user'))
        while work and not panel.sent:
            _run_work(work)
        assert panel.sent == [('goal:a', 3, None)]
        assert calls == ['blob:a', 'blob:a']
        assert not notices
    panel.close()
    app.processEvents()

def test_a_budget_terminal_asks_the_goal_instead_of_stopping_it_as_unsettled():
    """预算终态不是「还有没收尾的动作」：按目标重读一次，再由目标决定续作或可见停止。"""
    app, panel, goal, lane = _scenario()
    work, reads, sent = [], [], []

    def read(method, params):
        assert method == 'goal.read'
        reads.append(params['goalId'])
        return {'goalId': params['goalId'], 'storedRevision': 3, 'status': 'active',
                'decision': 'continue', 'uncovered': ['check']}

    panel.client.call = read

    def submit(owner, connection, card, **kwargs):
        assert owner is panel and connection is panel.connection
        sent.append((card.goal_id, kwargs['after_turn']))
        return True, ''

    view = _view('turn:budget')
    view.terminal_state = auto.TERMINAL_BUDGET
    with patch.object(auto, 'goal_connection', return_value=panel.connection),             patch.object(auto, 'run_action',
                         side_effect=lambda fn, receive: work.append((fn, receive))),             patch.object(auto, 'submit', side_effect=submit):
        goal._defer('goal:a', 'turn:create', 0)
        _finish(lane, goal, view)
        while work:
            _run_work(work)
    assert reads == ['goal:a'], '预算终态没有按目标重新读一次'
    assert not goal._stop_reasons, goal._stop_reasons
    assert sent == [('goal:a', 'turn:create')], sent
    panel.close()
    app.processEvents()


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


def _stop_with(reply):
    """直接把一张 `goal.read` 卡喂给续作判定，返回停因（`None` = 没停）。"""
    app, panel, goal, lane = _scenario()
    view = _view('turn:turn-1')
    lane.last_view = view
    lane.turn = None
    with patch.object(auto, 'goal_connection', return_value=panel.connection):
        goal._advance_one(('goal:a', lane, view, panel.client, 0, 'turn:turn-1'), reply, '')
    status = goal.status('goal:a')
    panel.close()
    app.processEvents()
    return status[1] if status else None


def test_a_paused_goal_is_not_explained_as_having_nothing_left():
    """引擎说暂停，停因就要说暂停。

    改前：`uncovered=[]` 先于状态判断，一句「引擎记录没有未覆盖判据」把「你暂停了」
    顶掉——用户读到的是"已经做完了"，而真实原因是他自己按的暂停。
    """
    reply = {'goalId': 'goal:a', 'storedRevision': 4, 'status': 'paused',
             'decision': 'continue', 'uncovered': [], 'consumedTurns': 1,
             'acceptance': {'criteria': [{'id': 'done', 'kind': 'artifact',
                                          'statement': '交付物在', 'required': True}]}}
    assert _stop_with(reply) == '目标已由你暂停。'


def test_a_goal_without_criteria_is_not_described_as_fully_covered():
    """没有判据 ≠ 判据都满足了：没有可核对的东西时要说"没有判据"，不许说"没有未覆盖"。"""
    reply = {'goalId': 'goal:a', 'storedRevision': 2, 'status': 'active',
             'decision': 'continue', 'uncovered': [], 'consumedTurns': 0,
             'acceptance': {'criteria': []}}
    reason = _stop_with(reply)
    assert '没有给出可核对的判据' in reason, reason
    assert '没有未覆盖判据' not in reason, reason
