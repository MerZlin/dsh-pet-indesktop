"""目标操作留痕只能用当前已知身份，不能在切换会话时等待引擎。"""

import json
import logging
import sys
from dataclasses import replace
from time import perf_counter

import pytest
from PySide6.QtCore import QThread

from pet.assistant import harness_session, message_recall
from pet.assistant.goal_action_history import GoalAction
from pet.assistant.harness_sessions import TranscriptPage
from pet.harness_client import HarnessTimeout
from tests.test_assistant_harness_attachments import _FakeClient, _panel, _release, app


class _AuthorityClient(_FakeClient):
    def __init__(self, fault):
        super().__init__()
        self.fault = fault
        self.calls = []

    def call(self, method, params, *, timeout=None):
        self.calls.append((method, QThread.currentThread() == app.thread(), timeout))
        assert method == 'history.memorySources'
        if self.fault is HarnessTimeout:
            raise HarnessTimeout('history.memorySources did not answer in time')
        return {'kind': 'historyMemorySources', 'authority': {'available': False}, 'sources': []}


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    panel, lane, _, workspace = _panel(tmp_path, assistant_harness_engine=harness_session.ENGINE_OFF)
    panel.config.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
    try:
        a = panel.current_session_id()
        assert panel.rename_session(a, '甲')
        panel.new_session()
        b = panel.current_session_id()
        assert panel.rename_session(b, '乙')
        panel.set_input_text('B 草稿')
        assert panel.select_session(a)
        panel.set_input_text('A 输入')
        app.processEvents()
        assistant = harness_session.HarnessAssistant(panel.config, workspace=workspace, script='unused')
        monkeypatch.setattr(assistant, 'client', lambda: assistant._client)
        monkeypatch.setattr(assistant, 'available', lambda: assistant._client is not None)
        lane._assistant = assistant
        yield panel, lane, assistant, a, b
    finally:
        lane._assistant._client = None
        _release(panel)


def _select(panel, session, expected):
    row = panel._row_of_session(session)
    assert row >= 0 and row != panel.session_list.currentRow()
    start = perf_counter()
    panel.session_list.setCurrentRow(row)
    elapsed = (perf_counter() - start) * 1000
    print(f'row switch {elapsed:.2f} ms, target={panel.current_session_id() == session}, '
          f'input={panel.input_text()!r}')
    assert panel.current_session_id() == session
    assert panel.input_text() == expected
    assert not panel._busy


@pytest.mark.parametrize('fault', [HarnessTimeout, ValueError])
@pytest.mark.parametrize('borrowable', [False, True], ids=['cached-only', 'connected'])
def test_sidebar_switch_keeps_drafts_without_online_authority(sessions, fault, borrowable, monkeypatch, caplog):
    panel, _, assistant, a, b = sessions
    if not borrowable:
        # 连接不能再借出时，用量与后台服务在 client() 处收口。identity 仍可直接用 _client。
        def unavailable():
            raise harness_session.HarnessUnavailable('connection unavailable')

        monkeypatch.setattr(assistant, 'client', unavailable)
        monkeypatch.setattr(assistant, 'available', lambda: False)
    history = panel.goal_action_history
    main = assistant.identity(b)
    action = GoalAction('stop', 'goal:main', 1, '主分支', '')
    assert history.record(history.wire_scope(main), action)
    client = assistant._client = _AuthorityClient(fault)
    # 用量行与后台服务也会独立取身份。实跑整条槽，逐次计量留痕恢复本身。
    restores = []
    restore = history.restore_local

    def measure_restore():
        before = len(client.calls)
        start = perf_counter()
        try:
            restore()
        finally:
            restores.append(client.calls[before:])
            print(f'restore_local {(perf_counter() - start) * 1000:.3f} ms, calls={restores[-1]}')

    monkeypatch.setattr(history, 'restore_local', measure_restore)
    errors = []
    monkeypatch.setattr(sys, 'excepthook', lambda kind, exc, tb: errors.append((kind, str(exc))))
    caplog.set_level(logging.INFO, logger='pet.assistant.goal_action_history')
    try:
        _select(panel, b, 'B 草稿')
        assert not history.widgets
        assert any(record.name == 'pet.assistant.goal_action_history' for record in caplog.records)
        panel.set_input_text('B 改稿')
        _select(panel, a, 'A 输入')
        _select(panel, b, 'B 改稿')
        assert errors == []
        assert restores == [[], [], []]
        if not borrowable:
            assert client.calls == []
    finally:
        print(f'{fault.__name__}: calls(method, gui, timeout)={client.calls}, slot errors={errors}')


def test_history_page_supplies_missing_authority(sessions):
    panel, lane, assistant, a, _ = sessions
    history = panel.goal_action_history
    main = assistant.identity(a)
    action = GoalAction('stop', 'goal:main', 1, '主分支', '')
    assert history.record(history.wire_scope(main), action)
    client = assistant._client = _AuthorityClient(HarnessTimeout)
    history.restore_local()
    assert not history.widgets
    fork = replace(main, branch_id='branch:fork')
    fork_action = replace(action, objective='引擎分支')
    assert history.record(history.wire_scope(fork), fork_action)
    pager = lane._history_surface()
    assert pager.start(TranscriptPage((), (), None, 0, client, fork))
    assert [row.lines() for row in history.widgets] == [[fork_action.text()]]
    assert history._is_current(history.wire_scope(fork))
    assert not history._is_current(history.wire_scope(main))
    assistant._client = _AuthorityClient(ValueError)
    assert not history._is_current(history.wire_scope(fork))
    history.restore_local()
    assert not history.widgets
    assert client.calls == assistant._client.calls == []


@pytest.mark.parametrize('fault', [HarnessTimeout, ValueError])
def test_publication_without_authority_fails_closed(sessions, fault):
    panel, _, assistant, a, _ = sessions
    history = panel.goal_action_history
    scope = history.wire_scope(assistant.identity(a))
    client = assistant._client = _AuthorityClient(fault)
    assert history._is_current(scope) is False
    history.publish(scope, GoalAction('stop', 'goal:old', 1, '旧回执', ''))
    assert not history.widgets
    assert client.calls == []


def test_offline_branch_registry_restores_only_matching_receipts(sessions):
    panel, _, assistant, _, b = sessions
    history = panel.goal_action_history
    main = history.wire_scope(assistant.identity(b))
    action = GoalAction('stop', 'goal:local', 1, '本地分支', '')
    assert history.record(main, replace(action, objective='主分支'))
    path = message_recall._branches_path(panel.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    registry = {main['sessionId']: {'branchId': 'branch:local'}}
    path.write_text(json.dumps(registry), encoding='utf-8')
    fork = history.wire_scope(assistant.identity(b))
    assert history.record(fork, action)
    _select(panel, b, '')  # B 的主分支草稿也不属于这个分支。
    assert [row.lines() for row in history.widgets] == [[action.text()]]
    assert history._is_current(fork)
    assert not history._is_current(main)
    path.write_text('{', encoding='utf-8')
    history.restore_local()
    assert not history.widgets
    assert history._is_current(main) is False
    assert history._is_current(fork) is False
    assert path.read_text(encoding='utf-8') == '{'


def test_unreadable_receipt_does_not_interrupt_draft_restore(sessions, monkeypatch):
    panel, _, assistant, _, b = sessions
    history = panel.goal_action_history
    scope = history.wire_scope(assistant.identity(b))
    assert history.record(scope, GoalAction('resume', 'goal:local', 1, '继续', 'turn:manual'))
    _select(panel, b, 'B 草稿')
    assert history.is_continuation('turn:manual')
    assert history._is_current(scope)
    assert not history._is_current(dict(scope, backendId='backend:other'))
    assert not history._is_current({})
    monkeypatch.setattr('pet.assistant.goal_action_history.read_json_dict', _fail_read)
    assert panel.select_session(b)
    assert panel.input_text() == 'B 草稿'
    assert not history.widgets
    assert not history.is_continuation('turn:manual')


def _fail_read(path):
    raise OSError('sidecar unavailable')
