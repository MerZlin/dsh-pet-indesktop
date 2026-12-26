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
from pet.assistant.panel import AssistantPanel
from pet.assistant.task_log import TaskLogDrawer, _TaskRow, format_total_duration
from pet.harness_client import SessionIdentity
from tests.assistant_qt_support import wait_for_qt
from tests.test_assistant_harness_sessions import _config, _release, app, write_script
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


@pytest.mark.parametrize('action', ['records', 'history', 'send'])
def test_cold_task_records_reuses_kept_connection_without_blocking_heartbeat(tmp_path, monkeypatch, action):
    entered, release, heartbeat = Event(), Event(), Event()
    gui = get_ident()
    client = _Client(1, lambda seq: _wire_event(seq, 'turn:a', 'turn_terminal', terminalState='completed'))

    def ping(*, nonce, timeout):
        assert nonce == 'kept' and timeout == harness_sessions.PROBE_TIMEOUT_S
        entered.set()
        assert get_ident() != gui, 'kept ping ran on GUI'
        assert release.wait(15)

    client.ping = ping
    config = _config(tmp_path / 'cfg', workspace=tmp_path, script=write_script(tmp_path, []))
    enabled = config.get('assistant_harness_engine')
    config.set('assistant_harness_engine', 'off')
    panel = AssistantPanel(config, service=_FakeService())
    kept = _assistant(config, client, monkeypatch)
    kept._client = client
    kept.close = lambda: None
    session_id = session_token(panel._current_session_id())
    harness_sessions.keep(config, session_id, kept)
    try:
        panel.show()
        config.set('assistant_harness_engine', enabled)
        panel.open_task_log_for_session(SID)
        drawer = panel.task_log_drawer
        assert wait_for_qt(entered.is_set, 10)
        QTimer.singleShot(0, drawer, heartbeat.set)
        assert wait_for_qt(heartbeat.is_set, 10) and drawer.is_loading()
        assert client.pages == 0
        if action != 'records':
            harness_sessions.note_session(config, SID)
            panel.back_to_conversation()
            panel.set_input_text('保留输入')
            if action == 'history':
                assert not panel.select_session(SID)
            else:
                panel.send_message()
            assert not release.is_set()
            assert '正在接回' in panel.state_text()
            assert '无法连接' not in panel.state_text()
            assert panel.input_text() == '保留输入' and not panel._busy
        release.set()
        assert wait_for_qt(lambda: panel._harness_lane._assistant is kept, 10)
        if action == 'records':
            assert wait_for_qt(lambda: not drawer.is_loading(), 10)
            assert drawer.harness_rows()[0].terminal == 'completed'
        else:
            assert panel.input_text() == '保留输入' and not panel._busy
            assert '正在接回' not in panel.state_text()
    finally:
        release.set()
        harness_sessions.drop_kept(session_id)
        _release(panel)
        app.processEvents()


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

def _task_lane():
    """一块假面板 + 一条真接线 + 一条 `task.spawn` 的父回合帧（与产品同一条路径）。"""
    from tests.test_assistant_task_tree import _Turn, _fake_panel, _lane, _spawn

    panel, _body, _layout = _fake_panel()
    panel.config = {}                 # `close()` 要读这条设置（关窗是否保留在途回合）
    lane = _lane(panel)
    lane.turn = _Turn('turn:t1', 'id1')
    view = SimpleNamespace(tools=(_spawn(),), turn_id='turn:t1', is_terminal=False)
    return panel, lane, view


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


def test_task_list_read_keeps_the_gui_heartbeat_and_never_stacks_requests():
    """IPC 卡住时：帧立刻返回、心跳照跳；同一时刻只有一条读取在飞（连点不堆请求）。

    修前 `_sync_task_tree` 在 GUI 线程里同步 `list_tasks`：一次慢 IPC 就把整个界面按在
    那里，而每一次重画又是一次新的 RPC。
    """
    from pet.assistant import harness_lane
    from tests.test_assistant_task_tree import _detached_info

    client = _GatedTaskClient([_detached_info()])
    panel, lane, view = _task_lane()
    lane.assistant = lambda: SimpleNamespace(client=lambda: client)
    try:
        started = time.monotonic()
        lane._sync_task_tree(view)
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, f'帧被 IPC 按住了：{elapsed:.3f}s'
        assert client.entered.wait(10), '后台读取根本没有派出去'
        assert client.calls[0][0] != get_ident(), 'RPC 跑在 GUI 线程上'
        assert lane._task_read_busy, '一次读取在飞时状态没记下来'

        heartbeat = Event()
        QTimer.singleShot(0, panel, heartbeat.set)
        assert wait_for_qt(heartbeat.is_set, 10), 'IPC 卡住期间 GUI 心跳没有跳'
        for _ in range(6):
            lane._sync_task_tree(view)
        assert len(client.calls) == 1, f'在飞期间又派了请求：{client.calls}'

        client.gate.set()
        assert wait_for_qt(lambda: not lane._task_read_busy, 10)
        assert {row.task_id for row in lane._task_rows.values()} == {'task:7-0001'}
        assert harness_lane.TASK_LIST_MAX_TURNS >= 1
        # 结果是按回合并进来的：同一次读取里那条 detached 事实已经上屏。
        assert all(row.detached for row in lane._task_rows.values())
    finally:
        client.gate.set()


def test_task_list_reads_are_not_a_fixed_poll_and_a_finished_turn_stops_asking():
    """没有新事实、也没有在跑的行：帧再多也不再问（不是定时轮询）。"""
    from tests.test_assistant_task_tree import _detached_info

    client = _GatedTaskClient([_detached_info(
        phase='settled', result={'status': 'committed', 'resultRevision': 3})])
    client.gate.set()
    panel, lane, view = _task_lane()
    lane.assistant = lambda: SimpleNamespace(client=lambda: client)
    try:
        lane._sync_task_tree(view)
        assert wait_for_qt(lambda: 'turn:t1' in lane._task_lists, 10)
        first = len(client.calls)
        assert first >= 1
        for _ in range(8):
            lane._sync_task_tree(view)
        assert wait_for_qt(lambda: not lane._task_read_busy, 10)
        assert len(client.calls) == first, f'空闲帧还在问列表：{client.calls}'
        assert {row.status for row in lane._task_rows.values()} == {'committed'}
    finally:
        client.gate.set()


def test_a_task_list_result_from_before_a_session_switch_is_dropped():
    """切会话之前派出去的读取：答案回来时按代次丢掉，一条也不许写进新会话的坞。"""
    from tests.test_assistant_task_tree import _detached_info

    client = _GatedTaskClient([_detached_info()])
    panel, lane, view = _task_lane()
    lane.assistant = lambda: SimpleNamespace(client=lambda: client)
    try:
        lane._sync_task_tree(SimpleNamespace(
            tools=view.tools, turn_id='turn:t1', session_id='session:a', is_terminal=False))
        assert client.entered.wait(10)

        # 切到另一条会话（同一面板）：在飞的那一次作废，新的那一帧按新会话记。
        lane._sync_task_tree(SimpleNamespace(
            tools=(), turn_id='turn:t2', session_id='session:b', is_terminal=False))
        assert lane._task_read_epoch >= 1
        client.gate.set()
        assert wait_for_qt(lambda: not lane._task_read_busy, 10)
        assert 'turn:t1' not in lane._task_lists, '旧会话的答案被写进了新会话的坞'
    finally:
        client.gate.set()


def test_closing_the_lane_drops_a_task_list_read_still_in_flight():
    """关窗：worker 还在跑也不等它；答案回来一条都不写（代次作废）。"""
    from tests.test_assistant_task_tree import _detached_info

    client = _GatedTaskClient([_detached_info()])
    panel, lane, view = _task_lane()
    lane.assistant = lambda: SimpleNamespace(client=lambda: client)
    try:
        lane._sync_task_tree(view)
        assert client.entered.wait(10)
        lane.turn = None
        lane.close()
        client.gate.set()
        assert wait_for_qt(lambda: not lane._task_read_busy, 10)
        assert lane._task_lists == {}, '关窗之后迟到的答案还写进来了'
    finally:
        client.gate.set()


def _settled_child():
    from tests.test_assistant_task_tree import _detached_info

    return _detached_info(phase='settled',
                          result={'status': 'committed', 'resultRevision': 4})


def _spawn_only_row(lane):
    """这一帧的**工具事实**：一行 task.spawn（与列表答案无关，任何连接都能重建它）。"""
    return {row.task_id: row.status for row in lane._task_rows.values()}


def test_a_landed_list_answer_from_the_previous_connection_is_dropped_on_reconnect():
    """旧连接的列表答案**已落地**、又有一条在飞之后换连线：旧快照不渲染，迟到也不写。

    修前 `_invalidate_task_reads()` 只换代次，`_task_lists/_task_canonical/_task_rows` 还在，
    下一帧仍把旧引擎的 committed 画进新连接的任务坞。
    """
    from tests.test_assistant_task_tree import _spawn

    old = _GatedTaskClient([_settled_child()])
    old.gate.set()
    new = _GatedTaskClient([])
    new.gate.set()
    panel, lane, view = _task_lane()
    # 与生产同形：连线就位之后 `assistant()` 回答的是**新**那一份。
    lane.assistant = lambda: lane._assistant or SimpleNamespace(client=lambda: old)
    other = _spawn('task:7-0002', operation='op-spawn-2')
    try:
        lane._sync_task_tree(view)
        assert wait_for_qt(lambda: 'turn:t1' in lane._task_lists, 10)
        assert _spawn_only_row(lane) == {'task:7-0001': 'committed'}, '前置：旧答案已落地'

        # 这一帧带来一条新事实（父回合末尾又派了一个 child），于是又派了一次读取；
        # 把它卡在闸门上：换连线的那一刻它还在飞。
        old.gate.clear()
        view2 = SimpleNamespace(tools=view.tools + (other,), turn_id='turn:t1',
                                is_terminal=False)
        lane._sync_task_tree(view2)
        assert wait_for_qt(lambda: len(old.calls) == 2, 10), old.calls

        panel.state_text = lambda: ''
        lane._connection_ready(
            SimpleNamespace(assistant=SimpleNamespace(client=lambda: new), notice=None))

        # 立即重画：行只从这一帧的工具事实重建，旧列表的 committed 不许留下。
        assert _spawn_only_row(lane) == {'task:7-0001': 'spawned',
                                         'task:7-0002': 'spawned'}, lane._task_rows
        assert lane._task_tree is not None and lane._task_tree.rows(), '重画把坞丢了'
        assert lane._task_lists == {} and lane._task_canonical == {}, lane._task_lists
        # 出生身份是从**这一帧的 spawn 事实**重建的，不是从旧快照继承的。
        assert lane._child_parents.get('task:7-0001') == ('id1', 'turn:t1'), lane._child_parents

        # 旧 worker 迟到：它手里那一份 committed 一条也不许写回来。
        old.gate.set()
        wait_for_qt(lambda: bool(lane._task_lists), 0.3)   # 给迟到投递一次落地的机会
        assert lane._task_lists == {}, '旧连接的答案写回来了'
        assert _spawn_only_row(lane) == {'task:7-0001': 'spawned',
                                         'task:7-0002': 'spawned'}, lane._task_rows

        # 新连接真的被问了一次，而且它的空答案是新的权威（旧 committed 不再参与）。
        lane._sync_task_tree(view)
        assert new.entered.wait(10), '换连线之后没有再读一次'
        assert wait_for_qt(lambda: 'turn:t1' in lane._task_lists, 10)
        assert lane._task_lists['turn:t1'].rows == (), lane._task_lists['turn:t1'].rows
    finally:
        old.gate.set()
        new.gate.set()


def test_a_landed_list_answer_from_the_previous_engine_is_dropped_on_engine_apply():
    """换引擎与换连线同一条纪律：旧引擎**已经落地**的列表答案不许留到新引擎里。"""
    old = _GatedTaskClient([_settled_child()])
    old.gate.set()
    panel, lane, view = _task_lane()
    lane.assistant = lambda: lane._assistant or SimpleNamespace(client=lambda: old)
    lane._assistant = SimpleNamespace(client=lambda: old, close=lambda: None)
    lane.engine_needs_restart = lambda: True
    panel._busy = False
    try:
        lane._sync_task_tree(view)
        assert wait_for_qt(lambda: 'turn:t1' in lane._task_lists, 10)
        assert _spawn_only_row(lane) == {'task:7-0001': 'committed'}, '前置：旧答案已落地'

        assert lane.apply_engine_now() is True
        assert _spawn_only_row(lane) == {'task:7-0001': 'spawned'}, lane._task_rows
        assert lane._task_lists == {} and lane._task_canonical == {}, lane._task_lists
        # 出生身份是从**这一帧的 spawn 事实**重建的，不是从旧快照继承的。
        assert lane._child_parents.get('task:7-0001') == ('id1', 'turn:t1'), lane._child_parents
    finally:
        old.gate.set()
