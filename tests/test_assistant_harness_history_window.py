import json
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from pet.assistant import harness_sessions
from pet.harness_client import HarnessClient
from pet.harness_client.transport import StdioTransport
from scripts.bench_session_open import body, events, seed_store
from tests.test_assistant_harness_sessions import _config, _pump, _release, app
from tests.test_harness_client_support import harness_binary, isolated, write_script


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
