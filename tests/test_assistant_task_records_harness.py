"""Task records use the Harness head, never the legacy audit."""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from pet.assistant import harness_projection, terminal_report
from pet.assistant.harness_session import HarnessUnavailable, session_token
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
