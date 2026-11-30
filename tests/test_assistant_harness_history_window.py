import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from pet.assistant import harness_sessions
from pet.assistant.panel import AssistantPanel
from pet.harness_client import HarnessClient
from pet.harness_client.transport import StdioTransport
from scripts.bench_session_open import body, events, seed_store
from tests.test_assistant_harness_sessions import _config, _pump, _release, app
from tests.test_harness_client_support import harness_binary, isolated, write_script


def test_open_reads_only_a_recent_window_and_pages_back_to_the_first_message(tmp_path, monkeypatch):
    size = 512
    session_id = f"session:bench-{size}"
    binary = harness_binary()
    assert binary is not None, "build pet-harness for this IPC test"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with isolated(tmp_path):
        monkeypatch.setenv("PET_HARNESS_BIN", str(binary))
        script = write_script(tmp_path, [])
        config = _config(tmp_path / "config", workspace=workspace, script=script)
        root = config.get("assistant_harness_root")
        with HarnessClient.open_stdio(
            root, binary=str(binary), script=str(script), workspace=str(workspace)
        ):
            pass
        seed_store(Path(root), list(events(size)))
        harness_sessions.note_session(config, session_id, title="seed")

        requests = []
        original_write = StdioTransport.write

        def count_write(transport, data):
            frame = json.loads(data)
            requests.append((frame["method"], frame.get("params", {})))
            return original_write(transport, data)

        monkeypatch.setattr(StdioTransport, "write", count_write)
        panel = AssistantPanel(config)
        try:
            panel.resize(1100, 800)
            panel.show()
            app.processEvents()
            lane = panel._harness_lane
            client = lane.assistant().client()
            projection = client.projection(lane.assistant().identity(session_id))
            assert projection.high_watermark == 0
            requests.clear()
            panel.select_session(session_id)
            assert projection.high_watermark == size and not projection.needs_resync
            assert [bubble.text() for bubble in panel._bubbles] == [
                body(size // 4, "提问"), body(size // 4, "回答")]
            attaches = [params for method, params in requests if method == "session.attach"]
            assert [params["cursor"]["mode"] for params in attaches] == ["live_only"]
            reads = [params for method, params in requests if method == "event.fetch"]
            assert sum(p["limitEvents"] for p in reads) < size, reads
            assert reads and min(p["fromSequence"] for p in reads) > 1, reads

            button = panel.findChild(QPushButton, "asstLoadOlderHistory")
            assert button is not None and button.text() == "载入更早的消息"
            app.processEvents()
            last = panel._bubbles[0]
            bar = panel.conversation.verticalScrollBar()
            pager = lane._history_pager
            seen = len(pager.events)

            original_fetch = client.fetch

            def offline(*args, **kwargs):
                raise OSError("temporary history fault")

            monkeypatch.setattr(client, "fetch", offline)
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            assert "正在载入" in button.text() and not button.isEnabled()
            assert _pump(lambda: button.isEnabled())
            assert "重试" in button.text()
            assert panel._bubbles[0] is last and len(panel._bubbles) == 2
            monkeypatch.setattr(client, "fetch", original_fetch)
            bar.setValue(bar.minimum())
            offset = last.mapTo(panel.conversation.viewport(), last.rect().topLeft()).y()
            before = len(requests)
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            assert _pump(lambda: len(panel._bubbles) > 2)
            assert any(method == "event.fetch" for method, _ in requests[before:])
            assert len(pager.events) > seen
            assert abs(last.mapTo(panel.conversation.viewport(), last.rect().topLeft()).y() - offset) <= 2

            for _ in range(size):
                if not button.isVisible():
                    break
                previous_count = len(pager.events)
                bar.setValue(bar.minimum())
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                assert _pump(lambda: len(pager.events) > previous_count)
            assert not button.isVisible()
            assert [event.sequence for event in pager.events] == list(range(1, size + 1))
            assert [bubble.text() for bubble in panel._bubbles] == [
                body(i, role) for i in range(1, size // 4 + 1) for role in ("提问", "回答")]
            assert projection.high_watermark == size and not projection.needs_resync
        finally:
            _release(panel)


def test_recent_projection_keeps_live_durable_and_display_that_raced_the_fetch():
    from pet.harness_client.projection import (
        SessionProjection, durable_from_envelope, event_from_notification,
    )
    from tests.test_harness_projection import display, durable

    projection = SessionProjection()
    next_turn = "turn:t2"
    live = event_from_notification(dict(display(1, 1, "already streaming", mode="snapshot"),
                                        identity=dict(display(1, 1, "")["identity"],
                                                      turnId=next_turn)))
    projection.apply_display(live)
    projection.apply_durable(durable_from_envelope(durable("user_intent", {}, 6, turnId=next_turn)))
    projection.apply_recent(tuple(durable_from_envelope(durable("user_intent", {}, n))
                                  for n in (4, 5)))
    assert projection.high_watermark == 6 and not projection.needs_resync
    assert tuple(event.sequence for event in projection.recent_events(10)) == (6,)
    assert projection.display_text() == "already streaming"
