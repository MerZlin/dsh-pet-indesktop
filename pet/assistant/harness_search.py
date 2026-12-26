"""Bounded, read-only source for the shared Harness transcript projection."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager

from ..harness_client.projection import durable_from_envelope
from . import harness_session, harness_sessions, message_recall
from . import session_search as search

_BODY = "category IN ('user_intent', 'model_message')"


def _database(config):
    return harness_session.harness_root(config).resolve() / "harness.sqlite3"


@contextmanager
def _read(database, cancel=None):
    search._check_cancel(cancel)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        if cancel is not None:
            db.set_progress_handler(cancel.is_set, 1000)
        try:
            yield db
        except sqlite3.OperationalError:
            search._check_cancel(cancel)
            raise


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (0, 0, 0)
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


class _StoreBlobs:
    def __init__(self, root, cancel, remaining):
        self.root = root
        self.cancel = cancel
        self.remaining = remaining

    def read_blob_text(self, digest):
        search._check_cancel(self.cancel)
        value = digest.removeprefix("sha256:")
        if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError("invalid Harness blob digest")
        with (self.root / "blobs" / "sha256" / value[:2] / value).open("rb") as blob:
            raw = blob.read(self.remaining + 1)
        self.remaining -= len(raw)
        if self.remaining < 0:
            raise _SessionTooLarge
        return raw.decode("utf-8")


class _SessionTooLarge(Exception):
    pass


class SearchSource:
    def __init__(self, config):
        self.config = config

    def candidates(self, cancel):
        database = _database(self.config)
        stamp = _stamp(database)
        if not stamp[0]:
            return ()
        wal = _stamp(database.with_name(database.name + "-wal"))
        titles = {meta.session_id: meta.title for meta in harness_sessions.list_sessions(self.config)}
        with _read(database, cancel) as db:
            rows = db.execute(
                f"SELECT session_id, MAX(recorded_at) AS activity FROM visible_history_events WHERE {_BODY} "
                "GROUP BY session_id ORDER BY activity DESC, session_id LIMIT ?",
                (search.MAX_SCAN_SESSIONS + 1,))
            candidates = []
            for sid, at in rows:
                search._check_cancel(cancel)
                branch = (message_recall.current_branch(self.config, sid)
                          or harness_session.BRANCH_DEFAULT)
                signature = (stamp, wal, branch, titles.get(sid, ""), at)
                candidates.append((f"harness:{database}:{sid}", signature,
                                   search.ASSISTANT_NAMESPACE, sid))
            return candidates

    def load(self, path, signature, character_id, sid, cancel):
        database = _database(self.config)
        _, _, branch, title, updated = signature
        budget = search.MAX_FILE_BYTES
        with _read(database, cancel) as db:
            rows = db.execute(
                f"SELECT length(CAST(envelope AS BLOB)), "
                "CASE WHEN length(CAST(envelope AS BLOB)) <= ? THEN envelope END "
                f"FROM visible_history_events WHERE session_id=? AND branch_id=? AND {_BODY} ORDER BY sequence",
                (budget, sid, branch))

            def events():
                nonlocal budget
                for size, raw in rows:
                    search._check_cancel(cancel)
                    budget -= size
                    if budget < 0:
                        raise _SessionTooLarge
                    yield durable_from_envelope(json.loads(raw))

            try:
                # Fold all eligible events before clipping messages, so later model messages
                # can replace an earlier reply in the same turn.
                body_events = tuple(events())
                reader = _StoreBlobs(database.parent, cancel, budget)
                turns = harness_sessions._transcript_turns(reader, body_events, strict=True)
            except _SessionTooLarge:
                return None
        search._check_cancel(cancel)
        messages = []
        preview = ""
        clipped_scan = False
        for ordinal, turn in enumerate(turns, 1):
            for role, text, event in turn.body_messages():
                search._check_cancel(cancel)
                if not text.strip():
                    continue
                if len(messages) >= search.MAX_MESSAGES_PER_SESSION:
                    clipped_scan = True
                    break
                indexed, clipped = search._index_text(text)
                if role == "user" and not preview:
                    preview = indexed[:search.PREVIEW_MAX_CHARS]
                messages.append(search._IndexedMessage(
                    harness_sessions.event_message_id(event), role,
                    str(event.envelope.get("recordedAt") or ""), len(messages), indexed, clipped,
                    turn=ordinal))
            if clipped_scan:
                break
        return search._IndexedSession(
            path, signature, sid, character_id, title, preview,
            str(body_events[0].envelope.get("recordedAt") or "") if body_events else "",
            updated, False, tuple(messages), sum(len(m.text) for m in messages),
            sum(m.truncated for m in messages), truncated_scan=clipped_scan)


def anchor_window(config, identity, message_id, high, recent_limit):
    scope = (identity.session_id, identity.branch_id)
    with _read(_database(config)) as db:
        row = db.execute(
            f"SELECT sequence, turn_id FROM visible_history_events WHERE event_id=? AND session_id=? "
            f"AND branch_id=? AND sequence<=? AND {_BODY}", (message_id, *scope, high)).fetchone()
        if row is None:
            raise harness_sessions.TranscriptAnchorUnavailable("这条消息已不在当前会话历史中")
        sequence, turn_id = row
        first_turn, last_turn = db.execute(
            "SELECT MIN(sequence), MAX(sequence) FROM visible_history_events WHERE session_id=? AND branch_id=? "
            "AND turn_id IS ? AND sequence<=?", (*scope, turn_id, high)).fetchone()
    limit = max(recent_limit, harness_sessions.OLDER_HISTORY_EVENTS)
    first = max(1, min(first_turn, high - limit + 1, sequence - limit // 2))
    last = min(high, first + limit - 1)
    if last < last_turn:
        first, last = max(1, last_turn - limit + 1), last_turn
    if first > first_turn:
        raise harness_sessions.TranscriptAnchorUnavailable("这轮历史超过单页上限，无法定位这条消息")
    return first, last
