"""真实目标投影 → goal_continue.submit → HarnessLane → 离线提交边界。"""

from types import SimpleNamespace

import pytest

from pet.assistant import goal_continue
from pet.assistant.harness_session import HarnessUnavailable, Submission
from pet.harness_client.client import HarnessClient, SubmitNotSent
from pet.harness_client.errors import HarnessRpcError, HarnessTransportClosed
from tests import test_assistant_goal_continue_window as store
from tests.test_assistant_fail_closed_dispatch import _harness_panel, _plan_lane, _release


@pytest.fixture
def dispatch(tmp_path):
    panel, _, _ = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    lane.session_id = store.SESSION
    lane._bound_panel_session_id = panel._current_session_id()
    assistant._client = assistant.client()
    assistant.refuse_next = False
    connection = SimpleNamespace(client=assistant.client, store_root=str(store._store(tmp_path, long=False)))
    original = assistant.submit_turn
    writes = []
    client = HarnessClient(SimpleNamespace(write=writes.append), request_timeout=0)
    client.hello = SimpleNamespace(instance_id='instance:test', instance_epoch=1)

    def prepare(text, **kwargs):
        turn = original(text, **kwargs)
        turn.submission = Submission(assistant.identity(kwargs['session_id']), 'submission:test',
                                     kwargs['payload_extra'])
        turn.submit = lambda: client.submit(turn.submission)
        return turn

    assistant.submit_turn = prepare
    try:
        yield panel, assistant, connection, client, writes
    finally:
        _release(panel)


def _submit(panel, connection):
    return goal_continue.submit(panel, connection, store._goal(), automatic_number=1, after_turn=store.TURN)


@pytest.mark.parametrize('fault', ['busy', 'not-sent', 'closed', 'subscribe', 'client-closed', 'rpc', 'lost-ack'])
def test_dispatch_outcome(dispatch, fault):
    panel, assistant, connection, client, writes = dispatch
    attempted = []

    def fail(*args, **kwargs):
        attempted.append(fault)
        raise {'busy': HarnessUnavailable, 'not-sent': SubmitNotSent,
               'closed': HarnessTransportClosed, 'subscribe': HarnessTransportClosed}[fault]('same reason')

    if fault == 'client-closed':
        client._closed.set()
    elif fault == 'subscribe':
        assistant._client.subscribe = fail
    elif fault == 'rpc':
        def reject(frame):
            writes.append(frame)
            raise HarnessRpcError(-32000, 'goal_refused', 'same reason')
        client.transport.write = reject
    elif fault != 'lost-ack':
        assistant.submit_turn = fail

    accepted, reason = _submit(panel, connection)
    assert not accepted
    if fault == 'lost-ack':
        assert len(writes) == 1 and panel._pending_submissions
        assert reason.ack_pending and not reason.retry_after
        assert not _submit(panel, connection)[0] and len(writes) == 1
    elif fault == 'rpc':
        assert len(writes) == 1 and 'same reason' in reason
        assert not getattr(reason, 'retry_after', False)
        assert not getattr(panel, '_pending_submissions', None)
    else:
        if fault == 'client-closed':
            assert len(assistant.turns) == 1
        else:
            assert attempted == [fault]
        assert not writes and not getattr(panel, '_pending_submissions', None)
        assert isinstance(reason, goal_continue.Refusal) and reason.retry_after


@pytest.mark.parametrize('other', ['session', 'branch', 'late-read', 'late-discovery', 'cancelled'])
def test_waiting_goal_only_drains_in_its_original_conversation(dispatch, monkeypatch, other):
    from pet.assistant import goal_autocontinue as auto
    from tests import test_goal_records_product_regressions as regr

    panel, assistant, connection, client, writes = dispatch
    lane = panel._harness_lane
    controller = panel.goal_autocontinue
    panel.config.set('assistant_goal_autocontinue', True)
    work, reads = [], []
    monkeypatch.setattr(auto, 'goal_connection', lambda owner: connection)
    monkeypatch.setattr(auto, 'run_action', lambda fn, receive: work.append((fn, receive)))
    monkeypatch.setattr(auto, 'goals_bound_to_turn', lambda *a, **kw: (store.GOAL,))
    branch = store.BRANCH
    monkeypatch.setattr(lane, '_selected_branch', lambda session: branch)
    original = assistant._client.call

    def read(method, params):
        if method == 'goal.read':
            reads.append(lane.composer_owner())
            return {'goalId': store.GOAL, 'storedRevision': 3, 'status': 'active',
                    'decision': 'continue', 'uncovered': ['check']}
        if method == 'goal.list':
            return {'goals': []}
        return original(method, params)

    assistant._client.call = read
    first = lane.composer_owner()
    a = regr._view(store.TURN)
    a.session_id, a.branch_id = first.session_id, first.branch_id
    lane.last_view = a
    if other == 'late-discovery':
        controller.terminal(lane, a)
    else:
        controller._defer(store.GOAL, store.TURN, 0)
        controller.reconsider()
        if other != 'late-read':
            client._closed.set()
            regr._run_work(work)
            assert store.GOAL in controller._awaiting_event and not work
            client._closed.clear()
    if other == 'late-read':
        action, deliver = work.pop()
        result = action()
        work.append((lambda: result, deliver))
    if other == 'branch':
        branch = 'branch:fork'
    else:
        lane.session_id = 'session:other'
    b = regr._view('turn:other')
    b.session_id, b.branch_id = lane.harness_session_id(), branch
    lane.last_view = b
    controller._seen.append(b.terminal_turn_id)
    if other == 'cancelled':
        b.terminal_state = auto.TERMINAL_CANCELLED
        controller.terminal(lane, b)
    controller.reconsider()
    for _ in range(4):
        if work:
            regr._run_work(work)
    assert not writes and not work and all(owner == first for owner in reads)
    assert store.GOAL in controller._deferred and '原会话' in controller.parked_state(store.GOAL)
    lane.session_id, branch, lane.last_view = store.SESSION, store.BRANCH, a
    controller.reconsider()
    regr._run_work(work)
    assert len(writes) == 1 and not work
    assert '末轮答复正文' in assistant.attempts[-1][0]
    assert first.matches(assistant.turns[-1].identity)
    assert '回执' in controller.parked_state(store.GOAL)
    controller.reconsider()
    assert not work and len(writes) == 1


@pytest.mark.parametrize('change', ['session', 'branch', 'during-preparation'])
def test_automatic_body_requires_matching_history_and_wire_owner(dispatch, change):
    panel, assistant, connection, _, writes = dispatch
    lane = panel._harness_lane
    if change == 'during-preparation':
        original = assistant.submit_turn

        def prepare(*args, **kwargs):
            turn = original(*args, **kwargs)
            turn.identity.branch_id = 'branch:new'
            return turn

        assistant.submit_turn = prepare
    elif change == 'session':
        lane.session_id = 'session:other'
    else:
        lane._selected_branch = lambda session: 'branch:other'
    accepted, reason = _submit(panel, connection)
    assert not accepted and not writes
    assert reason.retry_after and not reason.basis_changed
    assert len(assistant.attempts) == int(change == 'during-preparation')


def test_late_discovery_cannot_stop_another_sessions_waiting_goal(dispatch):
    from pet.assistant import goal_autocontinue as auto
    from tests import test_goal_records_product_regressions as regr

    panel, assistant, _, _, writes = dispatch
    lane = panel._harness_lane
    controller = panel.goal_autocontinue
    controller._defer(store.GOAL, store.TURN, 1)
    original = controller._deferred[store.GOAL]
    lane.session_id = 'session:other'
    before = regr._view('turn:before')
    before.session_id = lane.session_id
    lane.last_view = regr._view('turn:cancelled')
    lane.last_view.session_id = lane.session_id
    lane.last_view.terminal_state = auto.TERMINAL_CANCELLED
    pending = (before.terminal_turn_id, lane, before, assistant.client())
    controller._discovering = pending
    controller._discovered(pending, {store.GOAL: None}, '')
    assert controller._deferred.get(store.GOAL) == original and not writes
