import json
from pathlib import Path

import pytest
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
            window = harness_sessions.RECENT_HISTORY_EVENTS
            assert [bubble.text() for bubble in panel._bubbles] == [
                body(i, role) for i in range((size - window) // 4 + 1, size // 4 + 1)
                for role in ("提问", "回答")
            ]
            initial_bubbles = len(panel._bubbles)
            attaches = [params for method, params in requests if method == "session.attach"]
            assert [params["cursor"]["mode"] for params in attaches] == ["live_only"]
            reads = [params for method, params in requests if method == "event.fetch"]
            assert sum(p["limitEvents"] for p in reads) < size, reads
            assert reads and min(p["fromSequence"] for p in reads) > 1, reads

            button = panel.findChild(QPushButton, "asstLoadOlderHistory")
            assert button is not None and button.text() == "载入更早的消息"
            app.processEvents()
            first = panel._bubbles[0]
            bar = panel.conversation.verticalScrollBar()
            pager = lane._history_pager
            seen = len(pager.events)
            assert [event.sequence for event in pager.events] == list(range(size - window + 1, size + 1))

            original_fetch = client.fetch

            def offline(*args, **kwargs):
                raise OSError("temporary history fault")

            monkeypatch.setattr(client, "fetch", offline)
            button.click()
            assert "正在载入" in button.text() and not button.isEnabled()
            assert _pump(lambda: button.isEnabled())
            assert "重试" in button.text()
            assert panel._bubbles[0] is first and len(panel._bubbles) == initial_bubbles
            monkeypatch.setattr(client, "fetch", original_fetch)
            bar.setValue(bar.minimum())
            offset = first.mapTo(panel.conversation.viewport(), first.rect().topLeft()).y()
            before = len(requests)
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            assert _pump(lambda: len(panel._bubbles) > initial_bubbles)
            assert any(method == "event.fetch" for method, _ in requests[before:])
            assert len(pager.events) > seen
            assert abs(first.mapTo(panel.conversation.viewport(), first.rect().topLeft()).y() - offset) <= 2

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


@pytest.mark.parametrize('width,height', [(860, 580), (940, 680), (1440, 900)])
def test_recall_preserves_prefix_and_resends_only_on_the_new_head(tmp_path, width, height):
    from pet.assistant import message_recall
    from tests.test_assistant_panel import _FakeService
    from tests.test_assistant_recall_live_branch import _last_anchor, _settle

    with isolated(tmp_path):
        workspace = tmp_path / 'workspace'
        workspace.mkdir()
        script = write_script(tmp_path, [
            {'text': answer, 'finishReason': 'stop'}
            for answer in ('先看清单。', '按日期排序。', '按主题排序。')])
        config = _config(tmp_path / 'config', workspace=workspace, script=script)
        panel = AssistantPanel(config, service=_FakeService())
        try:
            panel.resize(width, height)
            panel.show()
            for text in ('列出待办。', '按日期排序。'):
                panel.set_input_text(text)
                panel.send_message()
                _settle(panel, text)
            lane = panel._harness_lane
            sid = panel.current_session_id()
            assistant = lane.assistant()
            original = harness_sessions.open_transcript(assistant, sid)
            _, removed = _last_anchor(lane)
            user = next(b for b in reversed(panel._bubbles) if b.role == 'user')
            user.set_hovered(True)
            user.recall_action.button.click()
            branch = message_recall.current_branch(config, sid)
            assert branch and branch != original.identity.branch_id
            pager = lane._history_pager
            assert _pump(lambda: pager.identity is not None and pager.identity.branch_id == branch
                         and pager._refresh is None, budget=25), panel.state_text()
            assert panel.input_text() == '按日期排序。'
            prefix = [(b.role, b.text()) for b in panel._bubbles]
            panel.set_input_text('按主题排序。')
            panel.send_message()
            assert lane.turn.identity.branch_id == branch
            _settle(panel, '重发')
            resent = [(b.role, b.text()) for b in panel._bubbles]
            page = harness_sessions.open_transcript(assistant, sid)
            assert page.is_current() and page.identity.branch_id == branch
            assert [prefix, resent] == [
                [('user', '列出待办。'), ('assistant', '先看清单。')],
                [('user', '列出待办。'), ('assistant', '先看清单。'),
                 ('user', '按主题排序。'), ('assistant', '按主题排序。')]]
            assert [t.user_text for t in page.turns] == ['列出待办。', '按主题排序。']
            assert panel._bubbles[0].recall_action_bound.branch_id == branch
            assert not original.is_current()
            for turn in page.turns:
                anchor = harness_sessions.event_message_id(turn.user_event)
                hit = harness_sessions.open_transcript(assistant, sid, message_id=anchor)
                assert hit.identity == page.identity and hit.turns == page.turns
            with pytest.raises(harness_sessions.TranscriptAnchorUnavailable, match='这条消息已不在当前会话历史中'):
                harness_sessions.open_transcript(assistant, sid, message_id=removed)
        finally:
            _release(panel)


def test_recall_long_prefix_pages_in_lineage_coordinates(tmp_path, monkeypatch):
    size = 512
    sid = f'session:bench-{size}'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with isolated(tmp_path):
        script = write_script(tmp_path, [])
        config = _config(tmp_path / 'config', workspace=workspace, script=script)
        root = config.get('assistant_harness_root')
        with HarnessClient.open_stdio(root, binary=str(harness_binary()), script=str(script),
                                      workspace=str(workspace)):
            pass
        rows = list(events(size))
        seed_store(Path(root), rows)
        harness_sessions.note_session(config, sid, title='long prefix')
        panel = AssistantPanel(config)
        try:
            panel.show()
            assert panel.select_session(sid)
            lane = panel._harness_lane
            pager = lane._history_pager
            client = pager.client
            calls = []
            read = client.canonical_history_page

            def trace(identity, before, *, limit_events, timeout=None):
                result = read(identity, before, limit_events=limit_events, timeout=timeout)
                calls.append((before, limit_events, result[1]))
                return result

            monkeypatch.setattr(client, 'canonical_history_page', trace)
            target = rows[-4]
            fork = client.recall(pager.identity, anchor_event_id=target['eventId'],
                                 turn_id=target['identity']['turnId'])
            assert fork.status == 'forked'
            assert _pump(lambda: pager.identity is not None and pager.identity.branch_id == fork.branch_id
                         and pager._refresh is None, budget=25), panel.state_text()
            assert [e.sequence for e in pager.events] == list(range(309, 509))
            assert calls == [(None, 200, 309)]
            pager.button.click()
            assert _pump(lambda: pager.button.isEnabled(), budget=15)
            assert calls[-1] == (309, 64, 245)
            assert [e.sequence for e in pager.events] == list(range(245, 509))
            assert client.projection(pager.identity).high_watermark == 0
            earlier, _ = harness_sessions.older_transcript(client, pager.identity, pager.events)
            assert [e.sequence for e in earlier] == list(range(181, 245))
            hit = harness_sessions.open_transcript(lane.assistant(), sid, message_id=rows[100]['eventId'])
            assert hit.identity == pager.identity and hit.is_current()
            assert len(hit.events) == 200 and hit.turns[25].user_text == body(26, '提问')
            assert calls[-1] == (201, 200, None)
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
