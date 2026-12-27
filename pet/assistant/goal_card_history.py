"""Read prior goal attestations from the connected engine's durable event snapshots."""

import json
import logging
import sqlite3
from contextlib import closing

from .goal_attest import SERVER_RECORD
from .memory_turn_refs import open_readonly, store_root_of

log = logging.getLogger(__name__)


def recorded_goal_sources(connection, goal_ids: set[str]) -> dict[str, str]:
    if not goal_ids or not (root := store_root_of(connection)):
        return {}
    db, problem = open_readonly(root)
    if db is None:
        log.debug("目标原话读不到：%s", problem)
        return {}
    placeholders = ",".join("?" for _ in goal_ids)
    try:
        with closing(db):
            rows = db.execute(
                "SELECT goal_id, document FROM harness_goal "
                f"WHERE goal_id IN ({placeholders}) AND json_valid(document)", tuple(goal_ids),
            )
            return {
                str(goal_id): str((json.loads(document) or {}).get("basis") or "")
                for goal_id, document in rows
            }
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        log.warning("目标原话读不到", exc_info=True)
        return {}


def previous_attestations(connection, revisions: dict[str, int]) -> dict[str, set[str]]:
    if not revisions or not (root := store_root_of(connection)):
        return {}
    db, problem = open_readonly(root)
    if db is None:
        log.debug("目标签认历史读不到：%s", problem)
        return {}
    found: dict[str, set[str]] = {}
    placeholders = ",".join("?" for _ in revisions)
    try:
        with closing(db):
            rows = db.execute(
                "SELECT goal_id, revision, document FROM harness_goal_events "
                f"WHERE goal_id IN ({placeholders})", tuple(revisions),
            )
            for goal_id, revision, document in rows:
                if revision >= revisions[goal_id]:
                    continue
                for proof in json.loads(document).get("evidence", ()):
                    if proof.get("independence") == SERVER_RECORD and proof.get("passed") is True:
                        found.setdefault(goal_id, set()).add(proof["criterionId"])
    except (sqlite3.Error, ValueError, AttributeError, TypeError, KeyError):
        log.warning("目标签认历史读不到", exc_info=True)
    return found
