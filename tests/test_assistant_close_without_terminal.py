import threading
import time


from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QWidget

from pet import qt_delivery
from pet.assistant import harness_lane, offthread
from pet.assistant.harness_session import HarnessClient, HarnessTurn, SessionIdentity, Submission


class EventBarrier(HarnessClient):
    def __init__(self):
        super().__init__(None)
        self.ack = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def next_event(self, *args, **kwargs):
        self.worker = threading.current_thread()
        self.entered.set()
        assert self.release.wait(5)
        return None

    def cancel(self, identity, **kwargs):
        self.ack = True
        return {"quiescent": False}


def relay_count(app):
    kinds = (harness_lane._Hop, harness_lane.background_mod.BackgroundBridge)
    return sum(isinstance(child, kinds) for child in app.children())


def drain(app):
    app.processEvents()  # qt_delivery pump
    app.processEvents()  # queued lane slots
    for receiver in list(app.children()) + list(app.topLevelWidgets()):
        app.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("queued", [True, False])
def test_stop_close_reclaims_relays(queued):
    app = QApplication.instance() or QApplication([])
    gui = threading.get_ident()
    drain(app)
    for _ in range(5):
        panel = QWidget()
        panel.config = {}
        lane = harness_lane.HarnessLane(panel)
        frames = []
        terminal = lane.on_terminal

        def receive(view):
            frames.append(view.terminal_state)
            terminal(view)

        lane.on_terminal = receive
        baseline = relay_count(app), len(offthread._REACH)
        hop = lane._hop_instance()
        bridge = lane._background_hop()
        destroyed = []
        for name, obj in (("hop", hop), ("bridge", bridge), ("port", bridge._hop)):
            obj.destroyed.connect(
                lambda *_, key=name: destroyed.append((key, threading.get_ident())),
                Qt.ConnectionType.DirectConnection,
            )
        client = EventBarrier()
        identity = SessionIdentity("profile:p", "backend:b", "session:s", "branch:main")
        turn = lane.turn = HarnessTurn(
            client, identity, submission=Submission(identity, "submission:test", {"text": "test"}),
            on_terminal=qt_delivery.channel(hop, "finished"),
            on_fault=qt_delivery.channel(hop, "fault"),
        )
        turn.harness_turn_id = "t"
        if queued:
            view = replace(turn.view(), terminal_state="cancelled", terminal_turn_id="t")
            initial = turn.view()
            turn.view = lambda: view if client.release.is_set() else initial
        turn.start()
        assert client.entered.wait(5)
        if queued:
            client.release.set()
            turn.join(5)
            assert not client.worker.is_alive() and turn._terminal_seen and not frames
        lane.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (client.ack and turn._closed):
            app.processEvents()
            time.sleep(0.01)
        assert client.ack and turn._closed
        panel.deleteLater()
        app.sendPostedEvents(panel, QEvent.Type.DeferredDelete)
        client.release.set()
        turn.join(5)
        assert not client.worker.is_alive() and turn.error is None
        drain(app)
        assert frames == (["cancelled"] if queued else [])
        assert (relay_count(app), len(offthread._REACH)) == baseline
        assert sorted(destroyed) == [(key, gui) for key in ("bridge", "hop", "port")]


def test_close_cancel_ack_before_inbox_drain_keeps_queued_terminal():
    app = QApplication.instance() or QApplication([])
    drain(app)

    class CancelBarrier(EventBarrier):
        def __init__(self):
            super().__init__()
            self.cancel_entered = threading.Event()
            self.cancel_release = threading.Event()

        def cancel(self, identity, **kwargs):
            self.cancel_entered.set()
            assert self.cancel_release.wait(5)
            self.ack = True
            return {"quiescent": False}

    panel = QWidget()
    panel.config = {}
    lane = harness_lane.HarnessLane(panel)
    frames = []

    def receive(view):
        frames.append(view.terminal_state)
        lane._maybe_retire_relays(view)

    lane.on_terminal = receive
    hop = lane._hop_instance()
    client = CancelBarrier()
    identity = SessionIdentity("profile:p", "backend:b", "session:close-race", "branch:main")
    turn = lane.turn = HarnessTurn(
        client, identity,
        submission=Submission(identity, "submission:close-race", {"text": "test"}),
        on_terminal=qt_delivery.channel(hop, "finished"),
        on_fault=qt_delivery.channel(hop, "fault"),
    )
    turn.harness_turn_id = "t"
    view = replace(turn.view(), terminal_state="cancelled", terminal_turn_id="t")
    initial = turn.view()
    turn.view = lambda: view if client.release.is_set() else initial
    try:
        turn.start()
        assert client.entered.wait(5)
        client.release.set()
        # GUI blocks on join and never pumps Qt events, so the consumer thread finishes
        # with `finished` still queued in qt_delivery._INBOX.
        turn.join(5)
        assert not client.worker.is_alive() and turn.error is None
        assert turn._consumer_done and turn._terminal_seen and frames == []

        lane.close()
        assert lane._close_cancel_token is not None and lane._hop is hop
        assert client.cancel_entered.wait(5)
        # Model the cancel-ACK Qt slot being dequeued before qt_delivery's inbox pump.
        lane._finish_close_cancel(turn, None)
        assert frames == []
        assert lane._hop is not None, "已排队终态尚未送达 lane 前不得同步退休跳板"

        for _ in range(6):
            drain(app)
        assert frames == ["cancelled"], frames
        assert lane._hop is None
    finally:
        client.release.set()
        client.cancel_release.set()
        turn.join(5)
        lane._close_cancel_token = None
        lane._retire_relays()
        panel.deleteLater()
        drain(app)
