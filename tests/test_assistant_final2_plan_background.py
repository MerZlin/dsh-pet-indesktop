"""FINAL2 的提交、刷新和按钮边界。脚本引擎使用独立的临时库。"""
from __future__ import annotations

import threading

import pytest

from pet.assistant import message_recall, plan_mode
from pet.assistant.harness_session import BRANCH_DEFAULT, session_token
from pet.assistant.plan_approval import APPROVED_PLAN_INSTRUCTION
from tests import test_assistant_harness_queue_identity as queue_ui
from tests import test_assistant_release_candidate_regressions as background
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_harness_queue_identity import A
from tests.test_assistant_plan_context_owner import A_STEPS, _projection


def _fork(lane):
    assistant = lane.assistant()
    turn_id = lane.history[-1].turn_id
    anchor = next(e['eventId'] for e in queue_ui.events(8) if e['category'] == 'user_intent'
                  and e['identity']['turnId'] == turn_id)
    report = assistant.client().recall(assistant.identity(A), anchor_event_id=anchor, turn_id=turn_id)
    assert report.forked
    return report.branch_id


history = queue_ui.history


@pytest.fixture
def planning(history, monkeypatch):
    panel, lane, _ = history
    local = panel.current_session_id()
    assert session_token(local) != A
    plan_mode.enter(panel.config, local)
    plan_mode.submit(panel.config, local, A_STEPS)
    monkeypatch.setattr(lane, '_plan_for_context', lambda: _projection(A_STEPS))
    return history


@queue_ui.pytestmark
@pytest.mark.parametrize('entry', ['send', 'retry', 'approve'])
def test_final_head_cannot_inherit_main_approval(planning, monkeypatch, entry):
    panel, lane, calls = planning
    assistant = lane.assistant()
    submit_turn = assistant.submit_turn
    inspected = []

    def switch_after_assembly(*args, **kwargs):
        branch = _fork(lane)
        turn = submit_turn(*args, **kwargs)
        inspected.append((branch, turn.identity, turn.submission.payload['context']['system']))
        return turn

    monkeypatch.setattr(assistant, 'submit_turn', switch_after_assembly)
    calls.clear()
    if entry == 'approve':
        panel.approve_plan()
    else:
        plan_mode.approve(panel.config, panel.current_session_id(), approval=lane.composer_owner())
        if entry == 'send':
            panel.set_input_text('普通问题')
            panel.send_message()
        else:
            lane._last = {'user_text': '再试', 'display_text': '再试'}
            lane._last_origin = lane._context_token()
            lane.retry_turn()
    [(branch, identity, system)] = inspected
    assert identity.session_id == A and identity.branch_id == branch != BRANCH_DEFAULT
    assert '计划已获用户批准' in system and all(step in system for step in A_STEPS)
    assert [sid for method, sid in calls if method == 'session.submit'] == []
    assert lane.turn is None and not panel._busy
    assert lane.composer_owner().matches(identity)
    monkeypatch.setattr(assistant, 'submit_turn', submit_turn)
    if entry == 'approve':
        assert not lane.retry_turn()
        assert not any(method == 'session.submit' for method, _ in calls)


@queue_ui.pytestmark
def test_cached_main_projection_cannot_supply_steps_after_adopting_fork(planning):
    panel, lane, calls = planning
    plan_mode.approve(panel.config, panel.current_session_id(), approval=lane.composer_owner())
    old_view = lane.last_view
    branch = _fork(lane)
    assert panel.select_session(A)
    assert lane.composer_owner().branch_id == branch
    assert old_view.branch_id == BRANCH_DEFAULT
    lane.last_view = old_view
    calls.clear()
    panel.set_input_text('新分支的问题')
    panel.send_message()
    assert [sid for method, sid in calls if method == 'session.submit'] == [A]
    system = lane.turn.submission.payload['context']['system']
    assert '计划已获用户批准' not in system and all(step not in system for step in A_STEPS)


@queue_ui.pytestmark
@pytest.mark.parametrize('entry', ['send', 'retry', 'approve'])
def test_shared_local_main_keeps_online_fork_steps(planning, entry):
    panel, lane, calls = planning
    local = panel.current_session_id()
    branch = _fork(lane)
    assert panel.select_session(A)
    assert lane.composer_owner().branch_id == branch
    assert message_recall.attribution_branch(panel.config, session_token(local)) in ('', BRANCH_DEFAULT)
    calls.clear()
    if entry == 'approve':
        panel.approve_plan()
    else:
        plan_mode.approve(panel.config, local, approval=lane.composer_owner())
        if entry == 'send':
            panel.set_input_text('继续')
            panel.send_message()
        else:
            lane._last = {'user_text': '再试', 'display_text': '再试'}
            lane._last_origin = lane._context_token()
            lane.retry_turn()
    assert [sid for method, sid in calls if method == 'session.submit'] == [A], panel.state_text()
    assert lane.turn.identity.branch_id == branch
    system = lane.turn.submission.payload['context']['system']
    assert '计划已获用户批准' in system and all(step in system for step in A_STEPS)


@queue_ui.pytestmark
def test_failed_approval_read_during_assembly_never_sends_bare_start(planning, monkeypatch):
    panel, lane, calls = planning
    snapshot = plan_mode.snapshot
    failed = threading.Event()

    def fail_worker_read(*args, **kwargs):
        if threading.current_thread() is not threading.main_thread():
            failed.set()
            raise OSError('plan unavailable during assembly')
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(plan_mode, 'snapshot', fail_worker_read)
    calls.clear()
    reason = panel.approve_plan()
    assert failed.is_set()
    assert [sid for method, sid in calls if method == 'session.submit'] == [], APPROVED_PLAN_INSTRUCTION
    assert '没有启动' in reason and not panel._busy
    assert lane.turn is None and panel._approved_plan_turn is None
    assert not lane.retry_turn()
    assert not any(method == 'session.submit' for method, _ in calls)


@queue_ui.pytestmark
def test_retry_of_explicit_approval_keeps_steps_without_projection(planning, monkeypatch):
    panel, lane, calls = planning
    monkeypatch.setattr(lane, '_plan_for_context', lambda: None)
    assert '已启动' in panel.approve_plan()
    assert wait_for_qt(lambda: lane.pending_question() is not None, budget=10)
    lane.pending_question()._skip.click()
    assert wait_for_qt(lambda: lane.turn is None and not panel._busy, budget=10)
    calls.clear()
    assert lane.retry_turn()
    assert [sid for method, sid in calls if method == 'session.submit'] == [A]
    system = lane.turn.submission.payload['context']['system']
    assert '计划已获用户批准' in system and all(step in system for step in A_STEPS)


@pytest.fixture
def services(tmp_path):
    panel, lane, client = background._background_panel(tmp_path)
    try:
        _, local_b = background._two_local_sessions(panel)
        assert wait_for_qt(lambda: not lane._background_busy, budget=5)
        a, b = lane.harness_session_id(), session_token(local_b)
        client.tasks.update({a: 'bg-A', b: 'bg-B'})
        client.list_calls.clear()
        yield panel, lane, client, local_b, a, b
    finally:
        client.release.set()
        background.harness._release(panel)


def test_switch_retires_rows_before_local_history_identity_lookup(services, monkeypatch):
    panel, lane, client, local_b, a, b = services
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: background._row_task_ids(lane) == ['bg-A'], budget=5)
    assistant = lane.assistant()
    identity = assistant.identity
    seen = []

    def observe(session):
        if session in (local_b, b):
            seen.append(background._row_task_ids(lane))
        return identity(session)

    monkeypatch.setattr(assistant, 'identity', observe)
    assert panel.select_session(local_b) and lane.harness_session_id() == b
    assert background._row_task_ids(lane) == []
    assert wait_for_qt(
        lambda: bool(seen) and background._row_task_ids(lane) == ['bg-B'], budget=5)
    assert seen and seen[0] == []


@pytest.mark.parametrize('failure', ['timeout', 'unavailable'])
@pytest.mark.parametrize('inflight', [True, False])
def test_unknown_b_drops_a_rows_and_allows_refresh(services, monkeypatch, failure, inflight):
    panel, lane, client, local_b, a, b = services
    if inflight:
        client.arm_block(a)
    assert lane.refresh_background_services()
    if inflight:
        assert client.entered.wait(10)
    else:
        assert wait_for_qt(lambda: background._row_task_ids(lane) == ['bg-A'], budget=5)
    assistant = lane.assistant()
    identity = assistant.identity

    def unavailable(session):
        if session == b:
            if failure == 'timeout':
                raise TimeoutError('history.memorySources')
            return None
        return identity(session)

    monkeypatch.setattr(assistant, 'identity', unavailable)
    assert panel.select_session(local_b) and lane.harness_session_id() == b
    client.release.set()
    assert wait_for_qt(lambda: not lane._background_busy, budget=5)
    assert background._row_task_ids(lane) == [] and lane._background_owner is None
    assert client.list_calls == [a]
    monkeypatch.setattr(assistant, 'identity', identity)
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: background._row_task_ids(lane) == ['bg-B'], budget=5)
    assert client.list_calls == [a, b]


@pytest.mark.parametrize('failed', [False, True])
def test_old_action_receipt_cannot_label_b_row(services, monkeypatch, failed):
    panel, lane, client, local_b, a, b = services
    client.tasks[b] = client.tasks[a]
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: background._row_task_ids(lane) == ['bg-A'], budget=5)
    entered = threading.Event()
    retain = client.background_retain

    def delayed(*args, **kwargs):
        entered.set()
        assert client.release.wait(15)
        if failed:
            raise TimeoutError('late A')
        return retain(*args, **kwargs)

    monkeypatch.setattr(client, 'background_retain', delayed)
    receipts = []
    lane._background_hop().acted.connect(lambda *args: receipts.append(args))
    lane._background_panel.row_widgets()[0].request_retain()
    assert entered.wait(10)
    assert panel.select_session(local_b)
    assert wait_for_qt(lambda: lane._background_owner is not None
                       and lane._background_owner.session_id == b, budget=5)
    row = lane._background_panel.row_widgets()[0]
    before = row.note_text()
    client.release.set()
    assert wait_for_qt(lambda: bool(receipts), budget=5)
    assert row.note_text() == before


@pytest.mark.parametrize('action', ['stop', 'retain'])
@pytest.mark.parametrize('current', ['unknown', 'other'])
def test_background_buttons_require_current_owner(services, monkeypatch, action, current):
    panel, lane, client, local_b, a, b = services
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: background._row_task_ids(lane) == ['bg-A'], budget=5)
    row = lane._background_panel.row_widgets()[0]
    assistant = lane.assistant()
    other = assistant.identity(b)
    monkeypatch.setattr(assistant, 'identity', lambda _: None if current == 'unknown' else other)
    if action == 'stop':
        row.stop_button.click()
        row.stop_button.click()
    else:
        row.request_retain()
    assert wait_for_qt(lambda: background._row_task_ids(lane) == []
                       and lane._background_owner is None, budget=5)
    assert not client.stop_calls and not client.retain_calls
