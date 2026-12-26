# -*- coding: utf-8 -*-
"""自动续作读「上一轮终态」的窗口（2026-12-10 P 长任务修复）。

修前 `goal_continue._previous_view` 把整轮事件读进内存，超过 4000 条一律返回 None；
自动续作于是把"这一轮太长"说成"没有可核对的已结算回合"，目标从此不再续作。
现在长回合按终态锚点读尾部若干页，内存有界；读不到时给出的原因也是真实的那一条。
"""

from __future__ import annotations

import json
import sqlite3

from pet.assistant import goal_continue
from pet.harness_client.projection import SessionProjection

SESSION = "session:window-test"
BRANCH = "branch:main"
TURN = "turn:long"
GOAL = "goal:long"
TERMINAL_SEQUENCE = 4003


def _envelope(sequence, category, payload):
    return {
        "identity": {
            "profileId": "profile:window", "backendId": "backend:window",
            "sessionId": SESSION, "branchId": BRANCH,
            "instanceId": "instance:window", "instanceEpoch": 1, "turnId": TURN,
        },
        "sequence": sequence,
        "category": category,
        "payload": payload,
    }


def _store(tmp_path, *, terminal=True, long=True):
    """一轮 4000+ 事件；终态在尾部（或按参数不给终态）。"""
    root = tmp_path / "store"
    root.mkdir()
    db = sqlite3.connect(root / "harness.sqlite3")
    db.executescript("""
        CREATE TABLE events (
            row_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, branch_id TEXT,
            sequence INTEGER, event_id TEXT UNIQUE, category TEXT, turn_id TEXT,
            operation_id TEXT, recorded_at TEXT, durable_at TEXT, published_at TEXT,
            transaction_id TEXT, envelope TEXT, row_digest TEXT);
        CREATE TABLE turns (
            turn_id TEXT PRIMARY KEY, session_id TEXT, branch_id TEXT, submission_id TEXT,
            started_at TEXT, terminal_state TEXT, terminal_event_id TEXT, terminal_at TEXT);
        CREATE TABLE harness_goal (goal_id TEXT, revision INTEGER, document TEXT);
    """)
    filler = 4001 if long else 3
    rows = []
    for sequence in range(1, filler + 1):
        rows.append((sequence, f"ev-{sequence}", "user_intent",
                     _envelope(sequence, "user_intent", {"intentKind": "user_message"})))
    rows.append((filler + 1, "ev-msg", "model_message",
                 _envelope(filler + 1, "model_message", {
                     "blocks": [{"kind": "text", "text": "末轮答复正文"}],
                     "finishReason": "stop"})))
    if terminal:
        rows.append((filler + 2, "ev-term", "turn_terminal",
                     _envelope(filler + 2, "turn_terminal",
                               {"terminalState": "delivered_unverified"})))
    for sequence, event_id, category, envelope in rows:
        db.execute(
            "INSERT INTO events (session_id, branch_id, sequence, event_id, category, turn_id,"
            " published_at, envelope) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (SESSION, BRANCH, sequence, event_id, category, TURN,
             "2026-12-10T00:00:00Z", json.dumps(envelope)))
    terminal_event_id = "ev-term" if terminal else None
    db.execute("INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (TURN, SESSION, BRANCH, "submission:test", "2026-12-10T00:00:00Z",
                "delivered_unverified" if terminal else None, terminal_event_id, None))
    db.execute("INSERT INTO harness_goal VALUES (?, ?, ?)",
               (GOAL, 3, json.dumps({"workspaceId": "ws:window", "lastTurnId": TURN})))
    db.commit()
    db.close()
    return root


def _goal():
    from types import SimpleNamespace

    return SimpleNamespace(goal_id=GOAL, revision=3, status="active", objective="复核差异",
                           uncovered=(), criteria=lambda: [])


def _connection(root):
    from types import SimpleNamespace

    client = SimpleNamespace()
    return SimpleNamespace(client=lambda: client, store_root=str(root)), client


class _Lane:
    turn = None

    def __init__(self, client):
        self.client = client
        self.sent = []

    def composer_owner(self):
        from pet.assistant.turn_queue import ComposerOwner

        return ComposerOwner(SESSION, BRANCH)

    def assistant(self):
        from types import SimpleNamespace

        return SimpleNamespace(_client=self.client, root="")

    def send_text(self, body, **kwargs):
        self.sent.append((body, kwargs))
        return True


class _Owner:
    _busy = False
    goal_action_history = None

    def __init__(self, lane):
        self._harness_lane = lane

    def preparing_attachments(self):
        return False

    def state_text(self):
        return ""

    def _answer_bubble(self):
        return None


def test_a_turn_over_the_projection_window_still_yields_its_terminal_view(tmp_path, monkeypatch):
    root = _store(tmp_path)
    applied = []
    original = SessionProjection.apply_recent

    def spy(self, events):
        applied.append(len(events))
        return original(self, events)

    monkeypatch.setattr(SessionProjection, "apply_recent", spy)
    why = []
    view = goal_continue._previous_view(str(root), _goal(), why=why)

    assert why == []
    assert view is not None
    assert (view.session_id, view.branch_id) == (SESSION, BRANCH)
    assert (view.terminal_turn_id, view.terminal_state) == (TURN, "delivered_unverified")
    assert view.body == "末轮答复正文"
    assert applied == [goal_continue._TAIL_PAGE_EVENTS], "long turns must not be read whole"
    assert applied[0] <= goal_continue._TAIL_PAGE_EVENTS * goal_continue._TAIL_PAGE_LIMIT


def test_a_long_turn_settles_automatic_continuation_instead_of_locking(tmp_path):
    root = _store(tmp_path)
    connection, client = _connection(root)
    lane = _Lane(client)
    accepted, reason = goal_continue.submit(
        _Owner(lane), connection, _goal(), automatic_number=2, after_turn=TURN)

    assert accepted, reason
    assert lane.sent, "the continuation turn must be submitted"
    body, wire = lane.sent[0]
    assert "末轮答复正文" in body
    assert body.startswith(f"用户原话：{_goal().objective}\n"), body[:200]
    assert "模型拟定的目标" not in body
    assert wire["goal_continuation"] == {"goalId": GOAL, "expectedRevision": 3}


def test_a_turn_without_a_terminal_reports_that_fact(tmp_path):
    root = _store(tmp_path, terminal=False)
    why = []
    view = goal_continue._previous_view(str(root), _goal(), why=why)

    assert view is None
    assert why == [goal_continue._NO_SETTLED_TURN]


def test_manual_continue_does_not_require_a_readable_previous_turn(tmp_path, monkeypatch):
    connection, client = _connection(tmp_path)
    lane = _Lane(client)
    monkeypatch.setattr(goal_continue, "_previous_view",
                        lambda root, goal, why=None: None)

    accepted, reason = goal_continue.submit(_Owner(lane), connection, _goal())
    assert accepted, reason
    assert lane.sent

    refused, why = goal_continue.submit(
        _Owner(_Lane(client)), connection, _goal(), automatic_number=1, after_turn=TURN)
    assert not refused
    assert why == goal_continue._NO_SETTLED_TURN
