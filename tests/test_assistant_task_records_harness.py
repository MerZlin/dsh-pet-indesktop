"""Task records use the Harness head, never the legacy audit."""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from pet.assistant import harness_projection, terminal_report
from pet.assistant.harness_session import HarnessUnavailable, session_token
from pet.assistant.panel import AssistantPanel
from pet.assistant.task_log import TaskLogDrawer, tool_label
from pet.harness_client import HarnessClient
from scripts.bench_session_open import events, seed_store
from tests.test_assistant_harness_sessions import (
    HARNESS_BINARY,
    _config,
    _pump,
    _release,
    app,
    isolated,
    write_script,
)
from tests.test_assistant_panel import _FakeService, _pump_deferred

requires_engine = pytest.mark.skipif(HARNESS_BINARY is None, reason="pet-harness is not built")


def _files(path):
    return {p.relative_to(path): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in path.rglob("*") if p.is_file()}


@requires_engine
def test_real_write_reaches_the_existing_drawer_without_a_record_copy(tmp_path, monkeypatch):
    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(HARNESS_BINARY))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write", "arguments": {
                "path": target.as_posix(), "content": "harness truth"}}], "finishReason": "tool_use"},
            {"text": "wrote the note", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config", workspace=workspace, script=script,
                         assistant_harness_root=str(tmp_path / "engine"))
        panel = AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("write the note")
            panel.send_message()
            assert _pump(lambda: not panel._busy)
            assert target.read_text(encoding="utf-8") == "harness truth"
            sid = panel._harness_lane.session_id
            client = panel._harness_lane.assistant().client()
            subscriptions = dict(client._subscriptions)
            assert _pump(lambda: not getattr(panel, "_rail_refresh_state", {}).get("ticket")), (
                "终态后的侧栏异步缓存登记尚未收口")
            before = _files(config.dir)
            assert panel.open_task_log_for_session(sid)
            drawer = panel.task_log_drawer
            assert _pump(lambda: not drawer.is_loading())
            row, = drawer.harness_rows()
            assert row.session_id == session_token(sid)
            assert row.terminal in harness_projection.TERMINAL_STATES
            line, = drawer.labels()
            assert tool_label("fs.write") in line
            assert terminal_report.DELIVERED_UNVERIFIED_STATE in line
            assert not row.tools[0].duration_provided and row.tools[0].duration_ms is None
            assert not (config.dir / "chat-agent-audit.jsonl").exists()
            assert before == _files(config.dir)
            assert subscriptions == client._subscriptions
        finally:
            _release(panel)


@requires_engine
def test_selector_and_older_pages_follow_a_real_recalled_branch(tmp_path, monkeypatch):
    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(HARNESS_BINARY))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        script = write_script(tmp_path, [])
        config = _config(tmp_path / "config", workspace=workspace, script=script,
                         assistant_harness_root=str(tmp_path / "engine"))
        root = config.get("assistant_harness_root")
        with HarnessClient.open_stdio(root, binary=str(HARNESS_BINARY), script=str(script),
                                      workspace=str(workspace)):
            pass
        sizes = tuple(range(4, 44, 4)) + (520,)
        frames = [event for size in sizes for event in events(size)]
        for frame in frames:
            if frame["identity"]["sessionId"] == "session:bench-4":
                frame["identity"]["branchId"] = "branch:non-main"
        # Two independent roots each start at their own sequence 1.
        for frame in events(12):
            if frame['sequence'] > 4:
                break
            frame['identity'].update(sessionId='session:bench-8', branchId='branch:other-root')
            frame['eventId'] += '-other-root'
            frame['identity']['turnId'] += '-other-root'
            if frame['category'] == 'turn_terminal':
                frame['payload']['turnId'] = frame['identity']['turnId']
            frame['watermark']['durableCommit']['transactionId'] += '-other-root'
            frames.append(frame)
        seed_store(Path(root), frames)
        panel = AssistantPanel(config, service=_FakeService())
        try:
            panel.show()
            assistant = panel._harness_lane.assistant()
            client = assistant.client()
            sid = "session:bench-520"
            identity = assistant.identity(sid)
            anchor = client.fetch(identity, 517, limit_events=1).events[0]
            report = client.recall(identity, anchor_event_id=anchor.envelope["eventId"],
                                   turn_id=anchor.identity.turn_id)
            assert report.branch_id and report.branch_id != identity.branch_id
            baseline = client.diagnostics()["counters"]["subscriptions"]
            before = _files(config.dir)
            list_page = client.list_sessions
            seen_cursors = []

            def tiny_page(**kwargs):
                seen_cursors.append(kwargs.get("cursor"))
                return list_page(**dict(kwargs, limit=2))

            monkeypatch.setattr(client, "list_sessions", tiny_page)
            panel.open_task_log_for_session("session:bench-8")
            drawer = panel.task_log_drawer
            assert _pump(lambda: not drawer.is_loading())
            assert not drawer.harness_rows() and not drawer.error_label.isHidden()
            assert any(seen_cursors)
            assert drawer.session_select.isEnabled()
            drawer.session_select.setCurrentIndex(drawer.session_select.findData("session:bench-4"))
            assert _pump(lambda: not drawer.is_loading())
            assert [row.turn_id for row in drawer.harness_rows()] == ["turn:4-000001"]
            for size in sizes:
                assert drawer.session_select.findData(f"session:bench-{size}") >= 0
            drawer.session_select.setCurrentIndex(drawer.session_select.findData(sid))
            assert _pump(lambda: not drawer.is_loading())
            assert drawer.harness_rows() and drawer.older_btn.isEnabled()
            for _ in range(12):
                if not drawer.older_btn.isEnabled():
                    break
                drawer.older_btn.click()
                assert _pump(lambda: not drawer.is_loading())
            ids = [row.turn_id for row in drawer.harness_rows()]
            assert ids == [f"turn:520-{i:06d}" for i in range(129, 0, -1)]
            assert not drawer.older_btn.isEnabled()
            assert _pump(lambda: client.diagnostics()["counters"]["subscriptions"] == baseline + 1,
                         budget=15)
            panel.back_to_conversation()
            assert _pump(lambda: client.diagnostics()["counters"]["subscriptions"] == baseline,
                         budget=15)
            assert before == _files(config.dir)
        finally:
            _release(panel)


@requires_engine
def test_long_turn_is_one_row_and_expands_without_losing_its_terminal(tmp_path, monkeypatch):
    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(HARNESS_BINARY))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        script = write_script(tmp_path, [])
        config = _config(tmp_path / "config", workspace=workspace, script=script)
        root = config.get("assistant_harness_root")
        with HarnessClient.open_stdio(root, binary=str(HARNESS_BINARY), script=str(script),
                                      workspace=str(workspace)):
            pass
        frames = list(events(8))
        intent, response, delivery, terminal = frames[-4:]
        from pet.assistant.harness_sessions import OLDER_HISTORY_EVENTS, RECENT_HISTORY_EVENTS

        total = RECENT_HISTORY_EVENTS + 6 * OLDER_HISTORY_EVENTS
        middle = [dict(response, eventId=f"event:long-{seq}", sequence=seq)
                  for seq in range(6, total - 1)]
        seed_store(Path(root), frames[:4] + [intent, *middle, dict(delivery, sequence=total - 1),
                                            dict(terminal, sequence=total)])
        panel = AssistantPanel(config, service=_FakeService())
        try:
            panel.open_task_log_for_session("session:bench-8")
            drawer = panel.task_log_drawer
            assert _pump(lambda: not drawer.is_loading())
            row, = drawer.harness_rows()
            assert row.truncated_turn and row.terminal == "delivered_unverified"
            for _ in range(6):
                assert drawer.older_btn.isEnabled()
                drawer.older_btn.click()
                assert _pump(lambda: not drawer.is_loading())
                assert drawer.harness_rows()[0].terminal == row.terminal
            assert not drawer.older_btn.isEnabled()
            newer, older = drawer.harness_rows()
            assert newer.turn_id == row.turn_id and not newer.truncated_turn
            assert newer.terminal == row.terminal and older.turn_id != row.turn_id
        finally:
            _release(panel)


def test_receipt_burst_queues_one_refresh_and_reads_off_gui(tmp_path, monkeypatch):
    from threading import get_ident
    from types import SimpleNamespace

    from PySide6.QtCore import QObject, Signal

    from pet.assistant.harness_records import RecordBatch, observe_schedule_receipts
    from pet.services import scheduler

    class Source(QObject):
        receipt_status_changed = Signal()

    source = Source()
    config = SimpleNamespace(dir=tmp_path)
    monkeypatch.setattr(scheduler, "assembly_for", lambda _: SimpleNamespace(scheduler_service=source))
    starts, reads = [], []

    def provider(focus, previous, cancel, watch):
        reads.append(get_ident())
        return RecordBatch(focus, (), None)

    def prepare():
        starts.append(get_ident())
        return provider

    drawer = TaskLogDrawer(config, records_provider=prepare)
    try:
        drawer.show()
        drawer.focus_session("session:a")
        assert _pump(lambda: not drawer.is_loading())
        starts.clear()
        reads.clear()
        observe_schedule_receipts(drawer, config)
        observe_schedule_receipts(drawer, config)
        for _ in range(3):
            source.receipt_status_changed.emit()
        assert not starts, "刷新不能进入发射者调用栈"
        assert _pump(lambda: bool(reads) and not drawer.is_loading())
        assert starts == [get_ident()]
        assert len(reads) == 1 and reads[0] != get_ident()
    finally:
        drawer.deleteLater()
        _pump_deferred()


def test_open_never_waits_for_records_and_focus_cancels_the_old_worker(tmp_path):
    from pet.assistant.harness_records import RecordBatch

    entered, release, cancelled, second = Event(), Event(), Event(), Event()

    def provider(focus, previous, cancel, watch):
        if focus == "session:a":
            entered.set()
            assert release.wait(20)
            if cancel.is_set():
                cancelled.set()
            raise AssertionError("late error must not render")
        second.set()
        return RecordBatch(focus, (), None)

    drawer = TaskLogDrawer(type("Config", (), {"dir": tmp_path})(), records_provider=lambda: provider)
    try:
        drawer.show()
        drawer.focus_session("session:a")
        assert entered.wait(10) and drawer.is_loading() and drawer.empty_hint_visible()
        drawer.focus_session("session:b")
        assert not second.is_set()
        release.set()
        assert _pump(lambda: second.is_set() and not drawer.is_loading(), budget=20)
        assert cancelled.is_set()
        assert drawer.focus_empty() and not drawer.error_label.isVisible()
    finally:
        release.set()
        drawer.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("error", [None, OSError("read failed"), HarnessUnavailable("no engine")])
def test_empty_and_read_errors_are_distinct(tmp_path, error):
    from pet.assistant.harness_records import RecordBatch

    def provider(focus, previous, cancel, watch):
        if error is not None:
            raise error
        return RecordBatch("", (), None)

    drawer = TaskLogDrawer(type("Config", (), {"dir": tmp_path})(), records_provider=lambda: provider)
    try:
        drawer.show()
        QTest.mouseClick(drawer.refresh_btn, Qt.MouseButton.LeftButton)
        assert _pump(lambda: not drawer.is_loading(), budget=10)
        assert drawer.empty_hint_visible() == (error is None)
        assert drawer.error_retry.isVisible() == (error is not None)
        if error is not None:
            assert type(error).__name__ in drawer.error_label.toolTip()
        assert not list(tmp_path.iterdir())
    finally:
        drawer.deleteLater()
        app.processEvents()
        _pump_deferred()


@requires_engine
def test_same_drawer_switches_truth_off_to_harness_and_back(tmp_path, monkeypatch):
    from pet.assistant import task_log
    from pet.chat.agent_timeline import TimelineDay
    from tests.test_assistant_task_log_focus_session import _now, _task

    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(HARNESS_BINARY))
        config = _config(tmp_path / "config", workspace=tmp_path,
                         script=write_script(tmp_path, [{"text": "online", "finishReason": "stop"}]))
        config.set("assistant_harness_engine", "off")
        calls = []

        def load(*args, **kwargs):
            calls.append(kwargs["strict_ownership"])
            return TimelineDay(day=_now().date(), tasks=(_task("legacy", "LEGACY REC"),))

        monkeypatch.setattr(task_log, "load_day", load)
        panel = AssistantPanel(config, service=_FakeService())
        try:
            panel.show()
            panel.open_task_log()
            drawer = panel.task_log_drawer
            assert any("LEGACY REC" in line for line in drawer.labels())
            assert calls == [True]
            panel.back_to_conversation()
            config.set("assistant_harness_engine", "stdio")
            panel.set_input_text("harness record")
            panel.send_message()
            assert _pump(lambda: not panel._busy)
            panel.open_task_log()
            assert panel.task_log_drawer is drawer
            assert _pump(lambda: bool(drawer.harness_rows()) and not drawer.is_loading())
            assert any(terminal_report.DELIVERED_UNVERIFIED_STATE in line for line in drawer.labels())
            assert not any("LEGACY REC" in line for line in drawer.labels())
            assert calls == [True]
            config.set("assistant_harness_engine", "off")
            assert panel._harness_lane.apply_engine_now()
            assert not drawer.harness_rows()
            assert any("LEGACY REC" in line for line in drawer.labels())
            assert calls == [True, True]
        finally:
            _release(panel)


@requires_engine
@pytest.mark.parametrize("before_delivery,mode", [(True, "clear"), (False, "delete"), (False, "recall")])
def test_other_connection_revokes_selected_rows_without_touching_live(
        tmp_path, monkeypatch, before_delivery, mode):
    from contextlib import closing
    from uuid import uuid4

    from functools import partial

    from pet.assistant import harness_records, harness_session
    from pet.harness_client import Submission
    from pet.harness_client.transport import NamedPipeTransport
    from tests.test_harness_client_support import WINDOWS

    if not WINDOWS:
        pytest.skip("two clients on a real named pipe require Windows")

    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(HARNESS_BINARY))
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        profile = f"profile:records-{uuid4().hex}"
        script = write_script(tmp_path, [{"text": "still live", "finishReason": "stop"}])
        config = _config(tmp_path / "config", workspace=workspace, script=script,
                         assistant_harness_engine="pipe")
        monkeypatch.setattr(harness_session, "HarnessAssistant",
                            partial(harness_session.HarnessAssistant, profile_id=profile))
        root = config.get("assistant_harness_root")
        with HarnessClient.open_stdio(root, binary=str(HARNESS_BINARY), script=str(script),
                                      workspace=str(workspace), profile_id=profile):
            pass
        frames = [dict(frame, identity=dict(frame["identity"], profileId=profile))
                  for frame in events(212)]
        seed_store(Path(root), frames)
        panel = AssistantPanel(config, service=_FakeService())
        entered, release = Event(), Event()
        try:
            panel.show()
            assistant = panel._harness_lane.assistant()
            first = assistant.client()
            identity = assistant.identity("session:bench-212")
            live = assistant.identity("session:records-live")
            live_receipt = first.attach(live).subscription_id
            baseline = first.diagnostics()["counters"]["subscriptions"]
            with closing(HarnessClient(NamedPipeTransport(first.profile_id, store_root=root), profile_id=first.profile_id)) as writer:
                writer.start()
                original = harness_records.read

                def gate(*args, **kwargs):
                    batch = original(*args, **kwargs)
                    if before_delivery and batch.page is not None and batch.page.rows and not entered.is_set():
                        entered.set()
                        assert release.wait(20)
                    return batch

                monkeypatch.setattr(harness_records, "read", gate)
                panel.open_task_log_for_session(identity.session_id)
                drawer = panel.task_log_drawer
                if before_delivery:
                    assert entered.wait(15)
                else:
                    assert _pump(lambda: bool(drawer.harness_rows()) and not drawer.is_loading())
                    assert drawer.older_btn.isEnabled()
                assert writer.diagnostics()["counters"]["subscriptions"] == baseline + 1
                notices = Event()
                unsubscribe = first.subscribe(lambda item: notices.set() if (
                    getattr(item, "kind", "") == "history_invalidated"
                    and item.params.get("mode") == mode) else None)
                try:
                    if mode == "recall":
                        anchor = frames[4]  # The first intent on a root has no history to fork.
                        recalled = writer.recall(identity, anchor_event_id=anchor["eventId"],
                                                 turn_id=anchor["identity"]["turnId"])
                        assert recalled.status == 'forked', recalled
                    else:
                        receipt = writer.call("history.invalidate", {
                            "identity": writer._identity_wire(identity), "mode": mode,
                        })
                        assert receipt["invalidated"]
                    assert notices.wait(15)
                    app.processEvents()
                    assert not drawer.harness_rows() and not drawer.older_btn.isEnabled()
                    release.set()
                    assert _pump(lambda: not drawer.is_loading(), budget=20)
                    assert not any(row.turn_id == "turn:212-000053" for row in drawer.harness_rows())
                    if mode != "recall":
                        assert not drawer.harness_rows()
                    panel.back_to_conversation()
                    assert _pump(lambda: writer.diagnostics()["counters"]["subscriptions"] == baseline,
                                 budget=15)
                    assert first._subscriptions[live.key] == live_receipt
                    first.submit(Submission(live, "submission:records-live", {"text": "after revocation"}))
                    assert _pump(lambda: first.projection(live).terminal, budget=30)
                    assert any(event.category == "turn_terminal" for event in first.projection(live).events)
                finally:
                    unsubscribe()
        finally:
            release.set()
            _release(panel)


@requires_engine
def test_late_attach_receipt_releases_only_itself_and_not_live(tmp_path, monkeypatch):
    from threading import Thread

    from pet.harness_client import HarnessTimeout, SessionIdentity

    with isolated(tmp_path):
        script = write_script(tmp_path, [])
        with HarnessClient.open_stdio(str(tmp_path / "engine"), binary=str(HARNESS_BINARY),
                                      backend_id="backend:local-harness", script=str(script),
                                      workspace=str(tmp_path)) as client:
            identity = SessionIdentity(client.profile_id, client.backend_id, "session:late", "branch:main")
            baseline = client.diagnostics()["counters"]["subscriptions"]
            entered, release, completed = Event(), Event(), Event()
            original_dispatch = client._dispatch
            result = []

            def dispatch(frame):
                if (frame.get("result") or {}).get("kind") == "attach" and not entered.is_set():
                    entered.set()
                    assert release.wait(20)
                original_dispatch(frame)

            def attach():
                try:
                    result.append(client.attach_history_reader(identity, timeout=1))
                except HarnessTimeout as error:
                    result.append(error)
                finally:
                    completed.set()

            monkeypatch.setattr(client, "_dispatch", dispatch)
            worker = Thread(target=attach, daemon=True)
            worker.start()
            try:
                assert entered.wait(10) and completed.wait(10)
                assert isinstance(result[0], HarnessTimeout)
            finally:
                release.set()
                worker.join(timeout=10)
            # Server registry, not the client's receipt map. No replacement attach
            # before this assertion (H would retire an orphan when replacing it).
            assert _pump(lambda: client.diagnostics()["counters"]["subscriptions"] == baseline,
                         budget=15)
            temporary = client.attach_history_reader(identity)
            assert temporary
            upgraded = client.attach(identity)
            client.detach_history_reader(identity, temporary)
            assert client.diagnostics()["counters"]["subscriptions"] == baseline + 1
            assert client._subscriptions[identity.key] == upgraded.subscription_id
            client.detach(upgraded.subscription_id)
            assert client.diagnostics()["counters"]["subscriptions"] == baseline

            # Lose a confirmed detach reply, not the detach itself. The old
            # receipt is no longer borrowable, even before compensation runs.
            lost = client.attach_history_reader(identity)
            request = client._request

            def lose_detach(method, params, *args, **kwargs):
                answer = request(method, params, *args, **kwargs)
                if (method == "session.detach" and params.get("subscriptionId") == lost
                        and params.get("reason") == "idle"):
                    raise HarnessTimeout("detach ACK lost")
                return answer

            monkeypatch.setattr(client, "_request", lose_detach)
            client.detach_history_reader(identity, lost)
            fresh = client.attach_history_reader(identity)
            assert fresh and fresh != lost
            assert client.diagnostics()["counters"]["subscriptions"] == baseline + 1
            client.detach_history_reader(identity, fresh)
            assert client.diagnostics()["counters"]["subscriptions"] == baseline


@requires_engine
@pytest.mark.parametrize('upgrade', ['recent', 'resume', 'read-only-traffic'])
def test_records_watch_keeps_authority_without_consuming_live_queue(tmp_path, monkeypatch, upgrade):
    from contextlib import closing
    from queue import Empty, Queue
    from threading import Thread
    from uuid import uuid4

    from functools import partial

    from pet.assistant import harness_session
    from pet.harness_client import HarnessTimeout, Submission
    from pet.harness_client.transport import NamedPipeTransport
    from tests.test_harness_client_support import WINDOWS

    if not WINDOWS:
        pytest.skip('two clients on a real named pipe require Windows')

    with isolated(tmp_path):
        monkeypatch.setenv('PET_HARNESS_BIN', str(HARNESS_BINARY))
        profile = f'profile:records-{uuid4().hex}'
        script = write_script(tmp_path, [{'text': 'still connected', 'finishReason': 'stop'}] * 9)
        config = _config(tmp_path / 'cfg', workspace=tmp_path, script=script,
                         assistant_harness_engine='pipe')
        monkeypatch.setattr(harness_session, 'HarnessAssistant',
                            partial(harness_session.HarnessAssistant, profile_id=profile))
        root = config.get('assistant_harness_root')
        with HarnessClient.open_stdio(root, binary=str(HARNESS_BINARY), script=str(script),
                                      workspace=str(tmp_path), profile_id=profile):
            pass
        seed_store(Path(root), [dict(frame, identity=dict(frame['identity'], profileId=profile))
                                for frame in events(4)])
        panel = AssistantPanel(config, service=_FakeService())
        ack, release_ack, release_old, old_released = Event(), Event(), Event(), Event()
        worker = None
        try:
            panel.show()
            assistant = panel._harness_lane.assistant()
            first = assistant.client()
            live = assistant.identity('session:records-live')
            target = assistant.identity('session:bench-4')
            live_receipt = first.attach(live).subscription_id
            first._queue = Queue(maxsize=16)
            with closing(HarnessClient(NamedPipeTransport(profile, store_root=root), profile_id=profile)) as writer:
                writer.start()
                count = lambda: writer.diagnostics()['counters']['subscriptions']  # noqa: E731
                baseline = count()
                panel.open_task_log_for_session(target.session_id)
                drawer = panel.task_log_drawer
                assert _pump(lambda: not drawer.is_loading() and bool(drawer.harness_rows()), budget=15)
                assert count() == baseline + 1
                old_receipt = first._subscriptions[target.key]

                if upgrade != 'read-only-traffic':
                    dispatch, detach = first._dispatch, first.detach_history_reader
                    attempted = Queue()
                    timed_out = Event()

                    def delay_ack(frame):
                        result = frame.get('result') or {}
                        if result.get('kind') == 'attach' and not ack.is_set():
                            attempted.put(result['subscriptionId'])
                            ack.set()
                            assert release_ack.wait(20)
                        dispatch(frame)

                    def delay_old_release(identity, receipt):
                        if receipt == old_receipt:
                            assert release_old.wait(20)
                        detach(identity, receipt)
                        if receipt == old_receipt:
                            old_released.set()

                    def attempt_upgrade():
                        try:
                            if upgrade == 'recent':
                                first.attach_recent(target, limit_events=2, timeout=1)
                            else:
                                first.attach(target, timeout=1)
                        except HarnessTimeout:
                            timed_out.set()

                    monkeypatch.setattr(first, '_dispatch', delay_ack)
                    monkeypatch.setattr(first, 'detach_history_reader', delay_old_release)
                    worker = Thread(target=attempt_upgrade, daemon=True)
                    worker.start()
                    assert ack.wait(10)
                    assert count() == baseline + 1  # H installed L before P sees its ACK.
                    assert timed_out.wait(10)
                    release_ack.set()
                    assert _pump(lambda: not drawer.is_loading() and bool(drawer.harness_rows()), budget=15)
                    replacement = first._subscriptions[target.key]
                    release_old.set()
                    assert old_released.wait(10)
                    assert replacement != old_receipt
                    assert replacement != attempted.get_nowait()
                    assert count() == baseline + 1
                else:
                    writer_receipt = writer.attach(target).subscription_id
                    # The projection already has a seeded terminal; consume each new
                    # terminal frame by sequence instead of accepting that stale one.
                    terminal_sequence = writer.projection(target).applied_sequence
                    for i in range(8):
                        writer.submit(Submission(target, f'submission:records-b-{i}', {'text': f'B {i}'}))
                        while True:
                            item = writer.next_event(timeout=15)
                            if (getattr(item, 'category', '') == 'turn_terminal'
                                    and item.sequence > terminal_sequence):
                                terminal_sequence = item.sequence
                                break
                    writer.detach(writer_receipt)
                    assert terminal_sequence > 16 and count() == baseline + 1
                    # Wait until the P reader has processed all earlier frames on its connection.
                    first.ping(nonce='records-queue-barrier', timeout=10)
                    assert first.failure is None
                    assert not first.projection(target).events
                    assert first._queue.empty()

                receipt = writer.call('history.invalidate', {
                    'identity': writer._identity_wire(target), 'mode': 'clear',
                })
                assert receipt['invalidated']
                assert _pump(lambda: not drawer.harness_rows() and not drawer.is_loading(), budget=15)
                assert drawer.error_label.isHidden(), drawer.error_label.toolTip()
                while True:
                    try:
                        item = first._queue.get_nowait()
                    except Empty:
                        break
                    assert getattr(item, 'kind', '') != 'history_invalidated'
                panel.back_to_conversation()
                assert _pump(lambda: count() == baseline, budget=15)
                assert first._subscriptions[live.key] == live_receipt
                first.submit(Submission(live, 'submission:records-a', {'text': 'A still live'}))
                while True:
                    item = first.next_event(timeout=15)
                    if getattr(item, 'category', '') == 'turn_terminal':
                        assert item.identity.session() == live
                        break
                assert first.projection(live).terminal and first.failure is None
        finally:
            release_ack.set()
            release_old.set()
            if worker is not None:
                worker.join(timeout=10)
            _release(panel)
