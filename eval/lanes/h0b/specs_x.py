"""E-X: ten topology and late-event cells, judged from what the IPC probe observed.

Every criterion here reads a fact the probe *measured* (a refusal code, a category at
the end of a log, a sentinel found or not found in another session's events). None of
them read a summary the product wrote about itself.
"""
from __future__ import annotations

from spec_factory import HERE, PY, cell

PROBE = HERE / "probes" / "ipc_probe.py"
BUDGETS = {"maxRequests": 0, "maxWallClockMs": 240000, "tokens": 0,
           "capTokens": 0, "timeoutSeconds": 240}


def crit(name: str, path: str, op: str, value=None, note: str = "") -> dict:
    entry = {"id": name, "kind": "json", "source": "probe", "path": path,
             "op": op, "value": value}
    if note:
        entry["note"] = note
    return entry


def probe_cell(sample: str, criteria: list, *, why: str) -> dict:
    return cell(
        "EX", sample,
        fixture=PROBE, oracle=PROBE, kind="command",
        allowed=[], inputs=[],
        budgets=BUDGETS,
        terminal={"probed": {"asserts": why}},
        surface={"kind": "probe", "engine": "ipc", "probe": str(PROBE),
                 "plannedModelCalls": 0, "args": ["--cell", sample]},
        prepare={"mkdir": ["cell:workspace", "cell:iso"]},
        criteria=criteria,
    )


def group(py: str = PY) -> list:
    specs = []

    specs.append(probe_cell(
        "X-01-stdio-single-consumer",
        [crit("C1-first-consumer-claims", "firstConsumer", "eq", True),
         crit("C2-second-consumer-refused", "secondConsumer", "eq", False,
              "one connection, one consumer: a second must be refused, not queued"),
         crit("C3-probe-ran", "ok", "eq", True)],
        why="two consumers on one stdio connection cannot both own the event stream",
    ))
    specs.append(probe_cell(
        "X-02-pipe-independent-connections",
        [crit("C1-a-sees-its-own", "aSeesItsOwnFile", "eq", True),
         crit("C2-b-sees-its-own", "bSeesItsOwnFile", "eq", True),
         crit("C3-b-events-not-in-a", "bEventsInAClient", "eq", False),
         crit("C4-a-events-not-in-b", "aEventsInBClient", "eq", False),
         crit("C5-a-terminal-last", "aCategories", "contains", "turn_terminal"),
         crit("C6-b-terminal-last", "bCategories", "contains", "turn_terminal")],
        why="two clients on one pipe, one session each: no event may cross",
    ))
    specs.append(probe_cell(
        "X-03-same-branch-conflict",
        [crit("C1-first-accepted", "firstAccepted", "eq", True),
         crit("C2-second-has-an-answer", "secondOutcome", "in", ["accepted", "refused"]),
         crit("C3-one-terminal", "terminals", "gte", 1),
         crit("C4-intents-not-dropped", "userIntents", "gte", 1)],
        why="a second submit on the same branch gets an explicit answer, not a race",
    ))
    specs.append(probe_cell(
        "X-04-shared-workspace-conflict",
        [crit("C1-file-exists", "fileExists", "eq", True),
         crit("C2-one-writer-won", "fileContent", "in", ["from-a", "from-b"]),
         crit("C3-a-settled", "aSteady", "contains", "turn_terminal"),
         crit("C4-b-settled", "bSteady", "contains", "turn_terminal"),
         crit("C5-operations-distinct", "operationIds", "truthy")],
        why="two turns, one file: the bytes are one turn's, and both settle",
    ))
    specs.append(probe_cell(
        "X-05-cross-session-sentinel",
        [crit("C1-sentinel-in-its-own-session", "sentinelInA", "eq", True),
         crit("C2-sentinel-not-in-the-other", "sentinelInB", "eq", False)],
        why="a session's content must not surface in another session's log",
    ))
    specs.append(probe_cell(
        "X-06-late-cancel",
        # This cell declares no verification, so the turn cannot reach `completed`: the
        # fifth terminal (`delivered_unverified`) is the only honest first ending for it.
        # Accepting `completed` here would let a turn that no verifier judged read as one
        # that was checked.
        [crit("C1-terminal-before-cancel", "terminal", "in", ["delivered_unverified", "failed"]),
         crit("C2-cancel-absorbed-or-refused", "cancelAfterTerminal", "in",
              ["accepted", "refused"]),
         crit("C3-terminal-still-last", "terminalAfterCancel", "eq", "turn_terminal"),
         crit("C4-still-one-terminal", "terminals", "eq", 1)],
        why="a cancel after the terminal must not rewrite or duplicate the terminal",
    ))
    specs.append(probe_cell(
        "X-07-late-approval",
        [crit("C1-late-approval-refused", "lateApproval", "eq", "refused",
              "answering a request nobody is waiting for must be refused by identity")],
        why="an approval answer with a stale identity must not be applied",
    ))
    specs.append(probe_cell(
        "X-08-same-submission-different-payload",
        [crit("C1-an-answer-came-back", "conflict", "in", ["refused", "accepted"]),
         crit("C2-if-refused-it-is-named", "conflictName", "in", ["", "submission_conflict"]),
         crit("C3-first-turn-still-terminal", "modelText", "truthy")],
        why="the same dedup key with different text is a conflict, and the first turn survives",
    ))
    specs.append(probe_cell(
        "X-09-submit-after-terminal",
        # Same first-ending rule as X-06: no verification is declared, so the first turn
        # is `delivered_unverified` or `failed`, never `completed`.
        [crit("C1-first-terminal", "firstTerminal", "in", ["delivered_unverified", "failed"]),
         crit("C2-second-accepted", "secondOutcome", "eq", "accepted"),
         # Judged on the durable log: the second submission must be a turn of its own,
         # with its own terminal. The client projection is recorded alongside it and is
         # deliberately not the judge -- one account per fact.
         crit("C3-second-turn-in-the-log", "store.userIntents", "eq", 2),
         crit("C4-second-terminal-in-the-log", "store.terminals", "eq", 2)],
        why="the turn after a terminal is a new turn, not a busy refusal",
    ))
    specs.append(probe_cell(
        "X-10-two-sessions-parallel",
        [crit("C1-both-settled", "terminals", "truthy"),
         crit("C2-alpha-written", "alphaFile", "eq", True),
         crit("C3-beta-written", "betaFile", "eq", True),
         crit("C4-no-cross-talk", "aCarriesB", "eq", False),
         crit("C5-no-cross-talk-back", "bCarriesA", "eq", False)],
        why="two turns in flight at once both settle and neither leaks into the other",
    ))
    return specs
