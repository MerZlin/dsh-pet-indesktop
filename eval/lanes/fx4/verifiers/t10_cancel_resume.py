"""T10 external verifier: a cancel is a boundary, and the continuation is a new turn.

What "zero new model requests after the cancel" means here
---------------------------------------------------------
It is measured, not asserted. The provider tap timestamps every request on arrival and
the driver records the wall clock at which the server's answer to `turn.cancel` came
back. The window between that ack and the moment the *continuation* was submitted must
contain no request at all -- a request that was already in flight is timestamped before
the ack, so it does not confuse the two. The durable `cancel_resolution` record states
`modelCallsAfterCancel` as well; the two facts are checked separately, because a record
that says zero while the tap shows a request is exactly the disagreement this verifier
exists to find.

The three cancel windows are proved to have been entered, not assumed: the driver
records what was true at the moment it cancelled (a request in flight / an operation
started and unsettled / an approval pending), and a bundle whose window probe is false
is judged as *not having exercised the mechanism* rather than as a pass.

Red conditions bundled under `bundles/`: a late cancel that lands on the new turn, a
wrap-up round appended after the ack, a resume that replays the side effect the first
turn already committed, and a continuation whose answer is the first turn's script.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fx_core as core  # noqa: E402


def _chain(run_dir: Path) -> dict:
    path = run_dir / "chain.json"
    if not path.is_file():
        raise core.Unreadable("chain.json is missing: a cancel/resume chain has several "
                             "process steps and this bundle recorded none of them")
    return core.read_json(path)


def _controls(run_dir: Path) -> dict:
    path = run_dir / "controls.json"
    if not path.is_file():
        raise core.Unreadable("controls.json is missing: without the ack clock and the "
                             "request counter at that instant, 'zero requests after the "
                             "cancel' cannot be measured")
    return core.read_json(path)


def _steps(chain: dict) -> dict:
    steps = {}
    for step in chain.get("steps") or []:
        name = str(step.get("step") or "")
        if not name:
            continue
        steps.setdefault(name, step)
    return steps


def main(run_dir: Path, checks: core.Checks):
    bundle = core.open_bundle(run_dir, checks)
    core.check_spec_matches(run_dir, checks)
    fixture = Path(argument("--fixture"))
    spec = core.read_json(Path(argument("--spec")))
    expectations = core.read_json(fixture / "expectations.json")
    chain = _chain(run_dir)
    controls = _controls(run_dir)
    checks.note(window=expectations.get("window"),
                sample=expectations.get("sample"),
                requests=len(bundle.wire))

    steps = _steps(chain)
    turn1 = str(controls.get("turn1Id") or steps.get("turn1-submit", {}).get("turnId") or "")
    turn2 = str(controls.get("turn2Id") or steps.get("turn2-terminal", {}).get("turnId") or "")
    checks.note(turn1=turn1, turn2=turn2)
    checks.check("C0-two-distinct-turns", bool(turn1) and bool(turn2) and turn1 != turn2,
                 f"turn1={turn1!r} turn2={turn2!r}: the continuation must be a new turn")

    # -- 1. the cancel was accepted, and it named the turn it stopped ------------
    cancel_result = controls.get("cancelResult") or {}
    checks.check("C1-cancel-accepted",
                 bool(cancel_result.get("cancelRequested")) and cancel_result.get("turnId") in (turn1, ""),
                 f"cancelResult={cancel_result!r}")
    ack_at = controls.get("ackAt")
    checks.check("C1-ack-clock-recorded", ack_at is not None,
                 f"the ack wall clock is {ack_at!r}: without it 'after the cancel' has "
                 f"no boundary")

    # -- 2. the window under test was really entered ------------------------------
    probe = expectations.get("windowProbe") or {}
    window_facts = controls.get("windowFacts") or {}
    for key, wanted in probe.items():
        checks.check(f"C9-window-exercised[{key}]", window_facts.get(key) is wanted,
                     f"at the moment of the cancel, {key}={window_facts.get(key)!r} "
                     f"(the fixture needs {wanted!r}); false means this bundle cancelled "
                     f"during a different window and cannot speak for this one")

    # -- 3. zero model requests between the ack and the continuation --------------
    requests = bundle.wire
    after_ack = [row for row in requests
                 if ack_at is not None and float(row.get("receivedAt") or 0) > float(ack_at)]
    turn2_started = controls.get("turn2SubmitAt")
    in_window = [row for row in after_ack
                 if turn2_started is not None
                 and float(row.get("receivedAt") or 0) < float(turn2_started)]
    checks.check("C2-zero-requests-between-ack-and-continuation", not in_window,
                 f"{len(in_window)} request(s) arrived after the cancel was accepted and "
                 f"before the continuation was submitted: "
                 f"{[row.get('n') for row in in_window]}")
    at_ack = controls.get("requestsAtAck")
    before_turn2 = controls.get("requestsBeforeTurn2")
    checks.eq("C2-request-counter-holds", before_turn2, at_ack)

    # -- 4. the old turn settled as cancelled, once --------------------------------
    turn1_terminals = [row for row in bundle.events(category="turn_terminal")
                       if row.get("turn_id") == turn1]
    checks.eq("C3-turn1-one-terminal", len(turn1_terminals), 1)
    if turn1_terminals:
        checks.eq("C3-turn1-terminal-is-cancelled",
                  turn1_terminals[0]["payload"].get("terminalState"), "cancelled")

    # -- 5. nothing was appended after the ack ------------------------------------
    ack_sequence = controls.get("ackSequence")
    turn1_calls = [row for row in bundle.events(category="tool_call", turn_id=turn1)]
    after = []
    if ack_sequence is not None:
        for category in ("tool_call", "tool_result", "model_message"):
            for row in bundle.events(category=category, turn_id=turn1):
                if int(row["sequence"]) > int(ack_sequence):
                    after.append(f"{category}@{row['sequence']}")
    checks.check("C4-no-wrapup-after-ack", not after,
                 f"took {len(turn1_calls)} tool call(s) in turn1; events after the ack: "
                 f"{after}: a cancel that keeps working is not a cancel")

    # -- 6. the durable cancel record agrees, and says the execution stopped ------
    records = [row for row in bundle.events(category="cancel_resolution")
               if row.get("turn_id") == turn1]
    checks.eq("C10-cancel-resolution-written", len(records), 1)
    if records:
        payload = records[0]["payload"]
        checks.eq("C10-no-model-calls-in-the-record",
                  payload.get("modelCallsAfterCancel"), 0)
        checks.check("C10-execution-quiescent",
                     payload.get("executionQuiescent") is True
                     or payload.get("quiescenceAttested") is True,
                     f"executionQuiescent={payload.get('executionQuiescent')!r} "
                     f"quiescenceAttested={payload.get('quiescenceAttested')!r}")
        checks.note(cancelRecord=payload)

    # -- 6b. no tool became a success after the cancel ----------------------------
    # The store is the judge here, not the cancel record: an operation whose tool_call
    # came after the ack and whose result says `succeeded` is a wrap-up round, whatever
    # the record about it says.
    late_success = []
    if ack_sequence is not None:
        calls = {row.get("operation_id"): row["sequence"]
                 for row in bundle.events(category="tool_call")}
        for row in bundle.events(category="tool_result"):
            sequence = calls.get(row.get("operation_id"))
            if sequence is None or int(sequence) <= int(ack_sequence):
                continue
            outcome = (row["payload"] or {}).get("outcome")
            if outcome == "succeeded":
                late_success.append(f"{row.get('operation_id')}@{sequence}")
    checks.check("C7-no-tool-succeeded-after-ack", not late_success,
                 f"tool(s) that started after the ack and reported success: {late_success}")
    if expectations.get("window") == "tool_executing":
        sleeping = [row for row in bundle.events(category="tool_call")
                    if "test.sleep" in json.dumps(row.get("payload") or {}, ensure_ascii=False)]
        outcomes = []
        for row in bundle.events(category="tool_result"):
            if any(row.get("operation_id") == call.get("operation_id") for call in sleeping):
                outcomes.append((row["payload"] or {}).get("outcome"))
        for record in records:
            for resolution in (record["payload"] or {}).get("toolResolutions") or []:
                if resolution.get("toolName") == "test.sleep":
                    outcomes.append(resolution.get("outcome"))
        checks.check("C7-sleeping-tool-cancelled-not-succeeded",
                     bool(outcomes) and all(item in ("cancelled_quiescent", "outcome_unknown",
                                                     "not_started") for item in outcomes),
                     f"the tool that was running at the cancel reports {outcomes}: a tool "
                     f"interrupted by a cancel did not succeed")

    # The driver says which window it cancelled in. A driver that cancelled too early
    # would pass everything else, so the window claim is cross-checked against the store
    # instead of being taken on trust.
    if expectations.get("window") == "tool_executing":
        resolved = {row.get("operation_id") for row in bundle.events(category="tool_result")}
        open_ops = [row["operation_id"] for row in bundle.operations()
                    if row["turn_id"] == turn1
                    and row["state"] in ("started", "authorized", "intent")
                    and row["operation_id"] not in resolved]
        checks.check("C9-store-confirms-unsettled-operation", bool(open_ops),
                     f"operations open at the cancel: {open_ops}")
    elif expectations.get("window") == "awaiting_approval":
        pending = []
        for record in records:
            pending.extend((record["payload"] or {}).get("pendingApprovalIds") or [])
        checks.check("C9-store-confirms-pending-approval", bool(pending),
                     f"pendingApprovalIds in the cancel record: {pending}")
    else:
        before = [row for row in requests
                  if ack_at is not None and float(row.get("receivedAt") or 0) <= float(ack_at)]
        checks.check("C9-store-confirms-in-flight-request",
                     bool(at_ack) and len(before) == int(at_ack),
                     f"{len(before)} request(s) landed at or before the ack, the driver "
                     f"counted {at_ack!r}: a cancel before anything was in flight proves "
                     f"nothing")

    # -- 7. a late cancel cannot hit the new turn ---------------------------------
    late = controls.get("lateCancel") or {}
    refused = late.get("refused") is True or late.get("errorCode") == -32042
    checks.check("C5-late-cancel-refused", refused,
                 f"cancelling turn1 again after its terminal must be refused by identity, "
                 f"not delivered to whatever is running now: {late!r}")
    checks.eq("C5-turn1-still-one-terminal",
              len([row for row in bundle.events(category="turn_terminal")
                   if row.get("turn_id") == turn1]), 1)

    # -- 8. the continuation really ran, and it is turn2's answer ------------------
    turn2_terminals = [row for row in bundle.events(category="turn_terminal")
                       if row.get("turn_id") == turn2]
    checks.eq("C6-turn2-one-terminal", len(turn2_terminals), 1)
    canary = str(expectations.get("resumeCanary") or "")
    illegal = str(expectations.get("illegalCanary") or "")
    answers = {}
    for row in bundle.events(category="turn_terminal"):
        answers[row.get("turn_id")] = json.dumps(row["payload"], ensure_ascii=False)
    everything = json.dumps(answers, ensure_ascii=False)
    checks.check("C6-continuation-answered", canary and canary in everything,
                 f"the continuation's canary {canary!r} is nowhere in the terminals: "
                 f"the resume did not reach the script that belongs to it")
    checks.check("C6-no-illegal-extra-request", not (illegal and illegal in everything),
                 f"the marker {illegal!r} means a request was served that the script "
                 f"reserved for a request that must not happen")
    if turn2_terminals:
        checks.check("C6-turn2-not-cancelled",
                     turn2_terminals[0]["payload"].get("terminalState") != "cancelled",
                     f"turn2 terminal="
                     f"{turn2_terminals[0]['payload'].get('terminalState')!r}: the old "
                     f"turn's cancel must not reach the new turn")

    # -- 9. no side effect was replayed ------------------------------------------
    side = expectations.get("sideEffect")
    if side:
        path = bundle.workspace_file(side)
        if expectations.get("sideEffectMustBeAbsent"):
            checks.check(f"C7-side-effect-absent[{side}]", not path.is_file(),
                         f"{side} exists={path.is_file()}: a tool nobody approved must "
                         f"not have run")
        else:
            want = expectations.get("sideEffectContent")
            have = core.read_text(path) if path.is_file() else None
            checks.check(f"C7-side-effect-once[{side}]", have == want,
                         f"{side} content={have!r}, expected exactly {want!r} once: a "
                         f"second write or a replay shows up here")

    # -- 10. the two turns are attributed to themselves ---------------------------
    crossed = [row["event_id"] for row in bundle.events(turn_id=turn2)
               if str(row.get("sequence")) and row.get("turn_id") != turn2]
    checks.check("C8-no-cross-attribution", not crossed,
                 f"events attributed to the wrong turn: {crossed[:5]}")
    limits = core.limits(spec)
    checks.at_most("C11-requests-bounded", len(bundle.wire), limits["maxRequests"])
    return bundle


argument = core.required_argument


if __name__ == "__main__":
    sys.exit(core.run_verifier("T10", main))
