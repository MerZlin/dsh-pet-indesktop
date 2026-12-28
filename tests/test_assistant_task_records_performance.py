"""Bounded task-record reads and GUI work, using a controlled RPC boundary."""
import time
from datetime import datetime, timezone
from threading import Event, get_ident
from types import SimpleNamespace
import weakref

import pytest
from PySide6.QtCore import QTimer

from pet.assistant import harness_records, harness_sessions
from pet.assistant.harness_session import session_token
from pet.assistant.task_log import TaskLogDrawer, _TaskRow, format_total_duration
from pet.harness_client import SessionIdentity
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_harness_sessions import _config, app, write_script
from tests.test_assistant_panel import _FakeService, _pump_deferred

SID = 'session:records'
IDENTITY = SessionIdentity('profile:default', 'backend:default', SID, 'branch:main')


def _event(sequence, turn, category, **payload):
    return SimpleNamespace(sequence=sequence, identity=SimpleNamespace(turn_id=turn),
                           category=category, payload=payload,
                           envelope={'recordedAt': datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()})


class _Client:
    failure = None

    def __init__(self, total, make_event):
        self.total = total
        self.make_event = make_event
        self.refs = []
        self.high_water = 0
        self.pages = 0

    def canonical_history_page(self, identity, before, *, limit_events, timeout):
        assert identity == IDENTITY
        assert not any(ref() is not None for ref in self.refs), 'prior raw page is still retained'
        high = self.total if before is None else before - 1
        low = max(1, high - limit_events + 1)
        page = tuple(self.make_event(seq) for seq in range(low, high + 1))
        self.refs = [weakref.ref(event) for event in page]
        self.high_water = max(self.high_water, len(page))
        self.pages += 1
        return page, low if low > 1 else None, (0, -1)

    def subscribe(self, callback):
        return lambda: None

    def attach_history_reader(self, identity, *, timeout):
        return None  # Borrowed live subscription.


class _Event(SimpleNamespace):
    pass


def _wire_event(sequence, turn, category, **payload):
    return _Event(**vars(_event(sequence, turn, category, **payload)))


def _assistant(config, client, monkeypatch):
    monkeypatch.setattr(harness_sessions, 'discover', lambda *args, **kwargs: (
        harness_sessions.HarnessSessionMeta(session_id=SID, branch_id=IDENTITY.branch_id),))
    monkeypatch.setattr(harness_records, 'resolve_harness_branch', lambda _, identity: identity.branch_id)
    return SimpleNamespace(config=config, client=lambda: client, profile_id=IDENTITY.profile_id,
                           backend_id=IDENTITY.backend_id)


def _drawer(tmp_path, client, monkeypatch):
    from functools import partial

    config = SimpleNamespace(dir=tmp_path)
    assistant = _assistant(config, client, monkeypatch)
    drawer = TaskLogDrawer(config, records_provider=lambda: partial(harness_records.read, assistant, SID))
    drawer.resize(720, 600)
    drawer.show()
    drawer.focus_session(SID)
    assert wait_for_qt(lambda: not drawer.is_loading(), 10)
    return drawer


def _older(drawer):
    assert drawer.older_btn.isEnabled()
    drawer.older_btn.click()
    assert wait_for_qt(lambda: not drawer.is_loading(), 10)
    assert drawer.error_label.isHidden(), drawer.error_label.toolTip()


def _drop(drawer):
    drawer.deleteLater()
    _pump_deferred()


def test_long_turn_releases_raw_pages_and_pairs_distant_operations(tmp_path, monkeypatch):
    total = harness_sessions.RECENT_HISTORY_EVENTS + 9 * harness_sessions.OLDER_HISTORY_EVENTS

    def make(seq):
        if seq == total:
            return _wire_event(seq, 'turn:long', 'turn_terminal', terminalState='delivered_unverified')
        if seq == total - 1:
            return _wire_event(seq, 'turn:long', 'tool_result', operationId='far', outcome='succeeded',
                               durationMs=1777)
        if seq == 2:
            return _wire_event(seq, 'turn:long', 'tool_call', operationId='far', toolName='fs.write')
        if seq == 1:
            return _wire_event(seq, 'turn:long', 'user_intent', text='intent')
        return _wire_event(seq, 'turn:long', 'model_message', blocks=[{'kind': 'text', 'text': 'reply'}])

    client = _Client(total, make)
    drawer = _drawer(tmp_path, client, monkeypatch)
    try:
        for _ in range(9):
            row, = drawer.harness_rows()
            assert row.terminal == 'delivered_unverified' and row.truncated_turn
            _older(drawer)
        row, = drawer.harness_rows()
        assert row.terminal == 'delivered_unverified' and not row.truncated_turn
        assert row.event_count == total
        tool, = row.tools
        assert (tool.name, tool.code, tool.duration_ms) == ('fs.write', 'succeeded', 1777)
        assert client.pages == 10
        assert client.high_water <= harness_sessions.RECENT_HISTORY_EVENTS
        assert not any(ref() is not None for ref in client.refs)
    finally:
        _drop(drawer)


def test_operation_overflow_is_named_and_durations_are_not_complete(tmp_path, monkeypatch):
    from pet.assistant.harness_record_fold import MAX_OPERATIONS

    def make(seq):
        return _wire_event(seq, 'turn:a', 'tool_call', operationId=f'op:{seq}', toolName='fs.read')

    drawer = _drawer(tmp_path, _Client(MAX_OPERATIONS + 3, make), monkeypatch)
    try:
        row, = drawer.harness_rows()
        assert len(row.tools) == MAX_OPERATIONS
        assert row.omitted_operation_events == 3 and not row.total_complete
        assert '另有 3 条操作事件未展开' in drawer.labels()[0]
    finally:
        _drop(drawer)


def test_nonconsecutive_older_turn_cannot_replace_newer_terminal_or_result(tmp_path, monkeypatch):
    monkeypatch.setattr(harness_sessions, 'RECENT_HISTORY_EVENTS', 2)
    monkeypatch.setattr(harness_sessions, 'OLDER_HISTORY_EVENTS', 2)
    frames = (
        _wire_event(1, 'turn:a', 'user_intent', text='intent'),
        _wire_event(2, 'turn:a', 'tool_call', operationId='a', toolName='fs.read'),
        _wire_event(3, 'turn:a', 'tool_result', operationId='a', outcome='failed', durationMs=5),
        _wire_event(4, 'turn:b', 'turn_terminal', terminalState='cancelled'),
        _wire_event(5, 'turn:a', 'turn_terminal', terminalState='completed'),
        _wire_event(6, 'turn:a', 'tool_result', operationId='a', outcome='succeeded', durationMs=42),
    )
    drawer = _drawer(tmp_path, _Client(len(frames), lambda seq: _Event(**vars(frames[seq - 1]))), monkeypatch)
    try:
        _older(drawer)
        _older(drawer)
        a, b = drawer.harness_rows()
        assert (a.turn_id, a.terminal, a.truncated_turn) == ('turn:a', 'completed', False)
        assert (a.tools[0].code, a.tools[0].duration_ms) == ('succeeded', 42)
        assert b.turn_id == 'turn:b' and b.terminal == 'cancelled'
    finally:
        _drop(drawer)


def test_zero_visible_rows_with_events_can_continue(tmp_path, monkeypatch):
    monkeypatch.setattr(harness_sessions, 'RECENT_HISTORY_EVENTS', 1)

    def make(seq):
        if seq == 2:
            return _wire_event(seq, 'turn:a', 'tool_result', operationId='a', outcome='succeeded')
        return _wire_event(seq, 'turn:a', 'tool_call', operationId='a', toolName='fs.read')

    drawer = _drawer(tmp_path, _Client(2, make), monkeypatch)
    try:
        assert not drawer.harness_rows() and not drawer.focus_empty()
        assert '继续' in drawer.empty_label.text()
        _older(drawer)
        row, = drawer.harness_rows()
        assert row.tools[0].code == 'succeeded'
    finally:
        _drop(drawer)


def test_many_short_turns_reuse_a_bounded_window_and_go_back_without_fetch(tmp_path, monkeypatch):
    monkeypatch.setattr(harness_sessions, 'RECENT_HISTORY_EVENTS', 16)
    monkeypatch.setattr(harness_sessions, 'OLDER_HISTORY_EVENTS', 16)
    client = _Client(16 * 45, lambda seq: _wire_event(seq, f'turn:{seq}', 'turn_terminal',
                                                     terminalState='completed'))
    binds = []
    original = _TaskRow.bind

    def bind(row, task):
        binds.append(task.turn_id)
        return original(row, task)

    monkeypatch.setattr(_TaskRow, 'bind', bind)
    drawer = _drawer(tmp_path, client, monkeypatch)
    try:
        top = drawer.row_widgets()[0].task_key()
        max_shells = max_binds = pulses = 0
        for _ in range(90):
            if not drawer.older_btn.isEnabled():
                break
            before = len(binds)
            heartbeat = Event()
            QTimer.singleShot(0, drawer, heartbeat.set)
            _older(drawer)
            assert wait_for_qt(heartbeat.is_set, 10)
            pulses += 1
            max_shells = max(max_shells, len(drawer._row_pool))
            max_binds = max(max_binds, len(binds) - before)
        assert client.pages == 45 and pulses >= 44
        assert len(drawer.harness_rows()) == client.total
        assert max_shells <= 60 and max_binds <= 60
        assert drawer.row_widgets()[-1].task_key() == (SID, 'turn:1')
        reads = client.pages
        while drawer.newer_btn.isEnabled():
            drawer.newer_btn.click()
        assert client.pages == reads
        assert drawer.row_widgets()[0].task_key() == top
    finally:
        _drop(drawer)


@pytest.mark.parametrize('with_second_tool', [False, True])
def test_result_only_page_does_not_hide_tool_or_claim_complete_duration(tmp_path, monkeypatch, with_second_tool):
    def event(seq, category, **payload):
        return _wire_event(seq, 'turn:page', category, **payload)

    frames = [event(1, 'user_intent', text='intent'),
              event(2, 'tool_call', operationId='x', toolName='fs.read'),
              event(3, 'tool_result', operationId='x', outcome='succeeded', durationMs=3000)]
    if with_second_tool:
        frames += [event(4, 'tool_call', operationId='y', toolName='fs.write'),
                   event(5, 'tool_result', operationId='y', outcome='succeeded', durationMs=2000)]
    frames.append(event(len(frames) + 1, 'turn_terminal', terminalState='completed'))
    monkeypatch.setattr(harness_sessions, 'RECENT_HISTORY_EVENTS', len(frames) - 2)
    drawer = _drawer(tmp_path, _Client(len(frames), lambda seq: _Event(**vars(frames[seq - 1]))), monkeypatch)
    try:
        row, = drawer.harness_rows()
        assert len(row.tools) == int(with_second_tool)
        assert '没调用工具' not in drawer.labels()[0]
        if with_second_tool:
            assert drawer.row_widgets()[0].duration_label.text() == '≥' + format_total_duration(2000)
        assert not row.total_complete
        _older(drawer)
        row, = drawer.harness_rows()
        assert [tool.name for tool in row.tools] == ['fs.read'] + (['fs.write'] if with_second_tool else [])
        assert row.total_complete
        assert drawer.row_widgets()[0].duration_label.text() == format_total_duration(
            5000 if with_second_tool else 3000)
    finally:
        _drop(drawer)


def test_result_slots_and_overflow_cannot_claim_no_tools(tmp_path, monkeypatch):
    from pet.assistant.harness_record_fold import MAX_OPERATIONS

    def make(seq):
        if seq == 1:
            return _wire_event(seq, 'turn:a', 'tool_call', operationId='outside', toolName='fs.read')
        return _wire_event(seq, 'turn:a', 'tool_result', operationId=f'op:{seq}', outcome='succeeded')

    drawer = _drawer(tmp_path, _Client(MAX_OPERATIONS + 1, make), monkeypatch)
    try:
        row, = drawer.harness_rows()
        assert not row.tools and row.omitted_operation_events == 1
        assert '另有 1 条操作事件未展开' in drawer.labels()[0]
        assert '没调用工具' not in drawer.labels()[0]
    finally:
        _drop(drawer)


# ---------------------------------------------------------------------------
# 子任务坞：列表读取是后台的（帧里零 RPC；一次在飞；迟到按代次作废）
# ---------------------------------------------------------------------------

class _GatedTaskClient:
    """`task.list` 的替身：先卡在闸门上（模拟一次慢 IPC），记下是谁、问了几次。"""

    def __init__(self, children):
        self.children = tuple(children or ())
        self.entered = Event()
        self.gate = Event()
        self.done = Event()
        self.calls = []
        self.fail = False

    def list_tasks(self, identity, *, turn_id=''):
        self.calls.append((get_ident(), identity, turn_id))
        self.entered.set()
        try:
            assert self.gate.wait(20), '读取闸门没有被放行'
            if self.fail:
                raise RuntimeError('连接断了')
            return SimpleNamespace(children=self.children)
        finally:
            self.done.set()


def _settled_child():
    from tests.test_assistant_task_tree import _detached_info

    return _detached_info(phase='settled',
                          result={'status': 'committed', 'resultRevision': 4})


def _spawn_only_row(lane):
    """这一帧的**工具事实**：一行 task.spawn（与列表答案无关，任何连接都能重建它）。"""
    return {row.task_id: row.status for row in lane._task_rows.values()}
