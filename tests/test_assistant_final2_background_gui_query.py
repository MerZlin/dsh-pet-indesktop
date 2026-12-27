"""后台服务刷新/动作不得在 GUI 线程同步解析在线身份（FINAL2 项 2 续）。"""
from __future__ import annotations

import threading
from time import perf_counter

import pytest
from PySide6.QtCore import QThread

from pet.assistant import harness_session, message_recall
from pet.assistant.harness_session import ENGINE_OFF, session_token
from pet.harness_client import HarnessTimeout
from pet.harness_client.client import BackgroundControl, BackgroundList
from tests import test_assistant_background_view as background_ui
from tests.test_assistant_harness_attachments import _FakeClient, _panel, _release, app
from tests.assistant_qt_support import wait_for_qt


class _AuthorityClient(_FakeClient):
    """脚本传输替身：记录线程/超时，可注入延迟与身份查询故障。"""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []
        self.list_calls: list[tuple] = []
        self.stop_calls: list[tuple] = []
        self.retain_calls: list[tuple] = []
        self.tasks: dict[str, str] = {}
        self.delay = 0.0
        self.fault = None

    def reset_records(self) -> None:
        self.calls.clear()
        self.list_calls.clear()
        self.stop_calls.clear()
        self.retain_calls.clear()

    def _wait(self) -> None:
        if self.delay:
            threading.Event().wait(self.delay)

    def call(self, method, params, *, timeout=None):
        self.calls.append((method, QThread.currentThread() == app.thread(), timeout))
        self._wait()
        assert method == 'history.memorySources'
        if self.fault is HarnessTimeout:
            raise HarnessTimeout('history.memorySources did not answer in time')
        if self.fault is ValueError:
            return {'kind': 'historyMemorySources',
                    'authority': {'available': False}, 'sources': []}
        return {'kind': 'historyMemorySources',
                'authority': {'available': True}, 'sources': []}

    def background_list(self, identity, **_kwargs):
        self.list_calls.append((str(identity.session_id),
                                QThread.currentThread() == app.thread()))
        task = self.tasks.get(str(identity.session_id), '')
        services = ([background_ui._service_wire(
            taskId=task, ownerSessionId=str(identity.session_id),
            ownerScope='turn', ownedByThisTurn=True, revision=3)] if task else [])
        wire = background_ui._list_wire(*services)
        wire['ownerSessionId'] = str(identity.session_id)
        return BackgroundList.from_wire(wire)

    def background_stop(self, identity, task_id, *, expected_revision=None, **_kwargs):
        self.stop_calls.append((str(identity.session_id), str(task_id), expected_revision))
        return BackgroundControl.from_wire({
            'kind': 'backgroundStop', 'taskId': str(task_id), 'ownerScope': 'session',
            'ownerSessionId': str(identity.session_id),
            'revision': int(expected_revision or 1) + 1, 'state': 'stopped',
            'duplicate': False, 'deadlineScope': 'session_end',
        })

    def background_retain(self, identity, task_id, *, expected_revision=None, **_kwargs):
        self.retain_calls.append((str(identity.session_id), str(task_id), expected_revision))
        return BackgroundControl.from_wire({
            'kind': 'backgroundRetain', 'taskId': str(task_id), 'ownerScope': 'session',
            'ownerSessionId': str(identity.session_id),
            'revision': int(expected_revision or 1) + 1, 'state': 'running',
            'duplicate': False, 'deadlineScope': 'session_end',
        })


def _row_ids(lane) -> list[str]:
    block = lane._background_panel
    if block is None:
        return []
    return [str(row.task_id()) for row in block.row_widgets()]


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    panel, lane, _, workspace = _panel(tmp_path, assistant_harness_engine=ENGINE_OFF)
    client = _AuthorityClient()
    assistant = harness_session.HarnessAssistant(
        panel.config, workspace=workspace, script='unused')
    assistant._client = client
    monkeypatch.setattr(assistant, 'client', lambda: client if assistant._client is not None else None)
    monkeypatch.setattr(assistant, 'available', lambda: assistant._client is not None)
    monkeypatch.setattr(message_recall, '_MEMORY_BRANCHES', {})
    monkeypatch.setattr(message_recall, '_UNSAVED', set())
    lane._assistant = assistant
    panel.goal_conversation_card.refresh = lambda: None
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
        client.tasks[session_token(a)] = 'bg-A'
        client.tasks[session_token(b)] = 'bg-B'
        assert wait_for_qt(lambda: not lane._background_busy, budget=5)
        client.reset_records()
        assert lane.refresh_background_services()
        assert wait_for_qt(lambda: _row_ids(lane) == ['bg-A'], budget=5), _row_ids(lane)
        assert wait_for_qt(lambda: not lane._background_busy, budget=5)
        client.reset_records()
        yield panel, lane, assistant, client, a, b
    finally:
        assistant._client = None
        _release(panel)


@pytest.mark.parametrize('fault', [HarnessTimeout, ValueError], ids=['timeout', 'unavailable'])
def test_switch_restores_draft_without_gui_identity_query(sessions, fault):
    panel, lane, _assistant, client, _a, b = sessions
    client.delay = 0.25
    client.fault = fault
    row = panel._row_of_session(b)
    assert row >= 0
    start = perf_counter()
    panel.session_list.setCurrentRow(row)
    elapsed = (perf_counter() - start) * 1000
    assert panel.current_session_id() == b
    assert panel.input_text() == 'B 草稿'
    assert not panel._busy
    assert elapsed < 150, f'切换被后台身份查询拖住：{elapsed:.1f} ms'
    assert wait_for_qt(
        lambda: (any(method == 'history.memorySources' for method, _, _ in client.calls)
                 and not lane._background_busy),
        budget=5)
    assert all(not gui for _method, gui, _timeout in client.calls), client.calls
    assert _row_ids(lane) == [] and lane._background_owner is None
    assert not client.stop_calls and not client.retain_calls

    client.fault = None
    client.delay = 0.0
    before = len(client.calls)
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: _row_ids(lane) == ['bg-B'], budget=5), _row_ids(lane)
    assert all(not gui for _method, gui, _timeout in client.calls[before:])
    assert lane._background_owner is not None
    assert lane._background_owner.session_id == session_token(b)


@pytest.mark.parametrize('fault', [HarnessTimeout, ValueError], ids=['timeout', 'unavailable'])
def test_unknown_b_never_shows_or_operates_a(sessions, fault):
    panel, lane, _assistant, client, _a, b = sessions
    assert _row_ids(lane) == ['bg-A']
    client.fault = fault
    assert panel.select_session(b)
    assert panel.input_text() == 'B 草稿'
    assert wait_for_qt(lambda: not lane._background_busy, budget=5)
    assert _row_ids(lane) == [] and lane._background_panel is None
    assert lane._background_owner is None
    assert not client.stop_calls and not client.retain_calls
    assert all(not gui for _method, gui, _timeout in client.calls), client.calls

    client.fault = None
    before = len(client.calls)
    assert lane.refresh_background_services()
    assert wait_for_qt(lambda: _row_ids(lane) == ['bg-B'], budget=5), _row_ids(lane)
    assert all(not gui for _method, gui, _timeout in client.calls[before:])
    assert lane._background_owner is not None
    assert lane._background_owner.session_id == session_token(b)


def test_delayed_switch_keeps_b_rows_and_ownership_off_gui(sessions):
    panel, lane, _assistant, client, _a, b = sessions
    client.delay = 0.25
    row = panel._row_of_session(b)
    start = perf_counter()
    panel.session_list.setCurrentRow(row)
    elapsed = (perf_counter() - start) * 1000
    assert panel.current_session_id() == b and panel.input_text() == 'B 草稿'
    assert elapsed < 150, f'切换被后台刷新拖住：{elapsed:.1f} ms'
    assert wait_for_qt(lambda: _row_ids(lane) == ['bg-B'], budget=5), _row_ids(lane)
    assert all(not gui for _method, gui, _timeout in client.calls), client.calls
    assert all(not gui for _sid, gui in client.list_calls), client.list_calls
    assert lane._background_owner is not None
    assert lane._background_owner.session_id == session_token(b)
    assert 'bg-A' not in _row_ids(lane)


@pytest.mark.parametrize('action', ['stop', 'retain'])
def test_background_action_keeps_owner_and_identity_work_off_gui(sessions, action):
    panel, lane, _assistant, client, a, _b = sessions
    row = lane._background_panel.row_widgets()[0]
    client.delay = 0.25
    start = perf_counter()
    if action == 'stop':
        row.stop_button.click()
        row.stop_button.click()
    else:
        row.request_retain()
    elapsed = (perf_counter() - start) * 1000
    assert elapsed < 150, f'后台动作在 GUI 线程等待身份：{elapsed:.1f} ms'
    calls = client.stop_calls if action == 'stop' else client.retain_calls
    assert wait_for_qt(lambda: bool(calls), budget=5)
    assert calls == [(session_token(a), 'bg-A', 3)]
    assert all(not gui for _method, gui, _timeout in client.calls), client.calls
    assert lane._background_owner is not None
    assert lane._background_owner.session_id == session_token(a)
    expected_note = '已停止' if action == 'stop' else '已保留'
    assert wait_for_qt(lambda: expected_note in row.note_text(), budget=5), row.note_text()
    assert panel.input_text() == 'A 输入'
