"""T11 external verifier: after a crash, the authority and the world must agree.

The question each kill point asks
---------------------------------
    1 before a read's result       a read was in flight; nothing outside changed, so the
                                  recovery pass may close it from read-only evidence and
                                  nobody has to be asked
    2 after a side effect, unsettled the world changed once and the store never settled
                                  it: only a person may say what that means
    3 after the terminal, before exit the turn already finished -- a restart must not
                                  publish a second terminal or repeat finalization

The judge is the pair (durable authority, external counter). Every check below reads
one of them, and the interesting failures are exactly the cases where they disagree:

    * the world changed but the authority says `not_executed`  -> "unknown read as never
      executed", the failure that lets a side effect be replayed
    * the authority closed a write from machine evidence       -> a machine attesting for
      a person
    * the counter went up after the restart                   -> the operation was replayed

A barrier that never fired (the process exited on its own, or the kill landed after the
tool had already settled) fails `K1` on purpose: a bundle that did not enter the window
it claims proves nothing about it.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fx_core as core  # noqa: E402


def _load(run_dir: Path, name: str, why: str):
    path = run_dir / name
    if not path.is_file():
        raise core.Unreadable(f"{name} is missing: {why}")
    return core.read_json(path)


def main(run_dir: Path, checks: core.Checks):
    bundle = core.open_bundle(run_dir, checks)
    core.check_spec_matches(run_dir, checks)
    fixture = Path(argument("--fixture"))
    spec = core.read_json(Path(argument("--spec")))
    expectations = core.read_json(fixture / "expectations.json")
    chain = _load(run_dir, "chain.json", "a kill/restart chain has several process steps")
    controls = _load(run_dir, "controls.json",
                     "the barrier facts and the reconcile record live here")
    checks.note(killPoint=expectations.get("killPoint"),
                sample=expectations.get("sample"))

    steps = {}
    for step in chain.get("steps") or []:
        steps.setdefault(str(step.get("step") or ""), step)

    # -- 1. the declared window was really entered --------------------------------
    facts = controls.get("barrierFacts") or {}
    checks.check("K1-barrier-fired", facts.get("fired") is True,
                 f"the barrier never fired: {facts!r}")
    checks.check("K1-kill-hit-a-live-process",
                 controls.get("processAliveAtKill") is True
                 and controls.get("cleanExitBeforeKill") is not True,
                 f"processAliveAtKill={controls.get('processAliveAtKill')!r} "
                 f"cleanExitBeforeKill={controls.get('cleanExitBeforeKill')!r}: a kill "
                 f"that lands after the process is gone exercises nothing")
    expected_signal = {
        "before_read_result": "no tool_result for the read existed at kill time",
        "after_side_effect_unsettled": "the external counter had moved and the store had "
                                       "not settled the operation",
        "after_terminal_before_exit": "the terminal event existed and the process was "
                                      "still alive",
    }.get(str(expectations.get("killPoint")), "")
    checks.check("K1-window-matches-the-fixture",
                 facts.get("window") == expectations.get("killPoint"),
                 f"window={facts.get('window')!r} vs fixture "
                 f"{expectations.get('killPoint')!r} ({expected_signal})")
    checks.check("K1-unsettled-at-kill", facts.get("unsettledAtKill") is True,
                 f"the operation under test was already settled when the process died, "
                 f"so this bundle did not exercise '{expectations.get('killPoint')}': "
                 f"{facts!r}")

    # -- 2. the authority ---------------------------------------------------------
    operations = {row["operation_id"]: row for row in bundle.operations()}
    watched = str(controls.get("operationId") or "")
    allowed_states = list(expectations.get("expectOperationStates") or [])
    if watched:
        state = (operations.get(watched) or {}).get("state")
        checks.check("K3-operation-state-known", state is not None,
                     f"operation {watched} is not in the store: {sorted(operations)}")
        checks.check("K3-operation-state-allowed", state in allowed_states,
                     f"operation {watched} state={state!r}, the fixture allows "
                     f"{allowed_states}")
        checks.note(operationState=state,
                    operationDetail=(operations.get(watched) or {}).get("detail"))
    else:
        checks.check("K3-operation-named", False,
                     "controls.json names no operationId: the verifier cannot tell which "
                     "operation the crash left behind")

    audits = bundle.recovery_audit()
    kinds = [row["kind"] for row in audits]
    checks.note(recoveryAudit=kinds)
    settled = [row for row in audits if row["kind"] == "turn_settled"]
    if expectations.get("expectRecoverySettlement"):
        checks.check("K3-recovery-wrote-a-settlement", bool(settled),
                     f"recovery audit kinds={kinds}: a restart that settled the orphan "
                     f"turn records it")
    checks.note(settlements=len(settled))

    # -- 3. machine evidence may only close what the whitelist allows -------------
    if expectations.get("humanAttestationRequired"):
        machine_closed = [row for row in audits
                          if row["kind"] in ("machine_evidence_matched",
                                             "operation_reconciled_by_evidence")]
        checks.check("K4-no-machine-attestation-for-a-side-effect", not machine_closed,
                     f"a write was closed by a machine: "
                     f"{[row['kind'] for row in machine_closed]}")
        owed = sum(int((row.get("payload") or {}).get("owedToPerson") or 0)
                   for row in settled if isinstance(row.get("payload"), dict))
        checks.at_least("K4-a-person-is-owed-an-answer", owed, 1)
        auto = sum(int((row.get("payload") or {}).get("machineReconciled") or 0)
                   for row in settled if isinstance(row.get("payload"), dict))
        checks.eq("K4-nothing-was-auto-reconciled", auto, 0)
        # A person's reconcile writes `operation_reconciled` too, so presence alone
        # proves nothing: what must not happen is the recovery pass writing it before
        # anybody answered. The audit log is ordered, and that order is the fact.
        first_settled = next((index for index, row in enumerate(audits)
                              if row["kind"] == "turn_settled"), None)
        early = [index for index, row in enumerate(audits)
                 if row["kind"] == "operation_reconciled"
                 and (first_settled is None or index <= first_settled)]
        checks.check("K4-no-auto-reconcile-audit", not early,
                     f"audit order={kinds}: `operation_reconciled` appeared at "
                     f"{early}, before the recovery pass settled the turn -- recovery "
                     f"closed it without being asked")
    else:
        checks.check("K4-machine-evidence-permitted", True,
                     "this kill point left only a read behind: the whitelist may close it "
                     "without asking anyone")

    # -- 4. the world did not move twice -----------------------------------------
    ledger = bundle.ledger()
    expected_count = int(expectations.get("externalCounter") or 0)
    checks.eq("K2-external-counter-matches", None if ledger is None else len(ledger),
              expected_count)
    per_operation = {}
    for row in bundle.events():
        if row["category"] == "tool_call":
            per_operation.setdefault(row.get("operation_id"), []).append(row["sequence"])
    twice = {key: value for key, value in per_operation.items() if len(value) > 1}
    checks.check("K2-no-operation-was-called-twice", not twice,
                 f"operations with more than one tool_call: {twice}")
    journal = controls.get("externalCounterTimeline") or []
    checks.check("K2-counter-never-moved-after-restart",
                 all(int(row.get("count") or 0) <= expected_count for row in journal)
                 if journal else True,
                 f"the external counter over the chain: {journal}")

    # -- 5. continuing is gated on the person, not on a promise ------------------
    before = controls.get("continueBeforeReconcile") or {}
    if expectations.get("humanAttestationRequired"):
        checks.check("K5-continue-refused-before-reconcile",
                     before.get("allowed") is False,
                     f"continuing while an operation is unresolved must be refused or "
                     f"held: {before!r}")
        checks.eq("K5-no-request-for-the-blocked-continue",
                  before.get("requestsAfter"), before.get("requestsBefore"))

    # -- 6. the human's word is recorded as a human's word -----------------------
    reconcile = controls.get("reconcileRecord") or {}
    if expectations.get("humanAttestationRequired"):
        checks.check("K6-reconcile-recorded", bool(reconcile.get("eventId")),
                     f"reconcileRecord={reconcile!r}")
        checks.eq("K6-owner-is-the-user", reconcile.get("reconcileOwner"), "user")
        checks.eq("K6-attestation-is-user-attested", reconcile.get("attestation"),
                  "user_attested")
        checks.check("K6-attestation-says-what-was-checked",
                     bool(reconcile.get("note")) or bool(reconcile.get("evidenceRef")),
                     f"note={reconcile.get('note')!r} "
                     f"evidenceRef={reconcile.get('evidenceRef')!r}: an attestation with "
                     f"nothing said is not an answer")
        checks.check("K6-audit-kind-is-the-manual-one", "operation_reconciled" in kinds,
                     f"audit kinds={kinds}")

    # -- 7. what the tool result is allowed to say -------------------------------
    allowed_outcomes = expectations.get("expectToolResultOutcomes")
    if watched and allowed_outcomes:
        outcomes = []
        for row in bundle.events(category="tool_result"):
            if row.get("operation_id") != watched:
                continue
            payload = row["payload"] or {}
            outcomes.append((payload.get("outcome"), payload.get("pairState")))
        checks.note(toolResultOutcomes=outcomes)
        checks.check("K7-unknown-stays-unknown",
                     bool(outcomes) and all(outcome in allowed_outcomes
                                            for outcome, _pair in outcomes),
                     f"the tool result for {watched} says {outcomes}; the fixture allows "
                     f"{allowed_outcomes}: a person's attestation must never be rendered "
                     f"as a successful execution")
        if expectations.get("humanAttestationRequired"):
            checks.check("K7-pair-state-is-audit-only",
                         all(pair_state in ("audit_only", "unpaired_synthetic")
                             for _outcome, pair_state in outcomes),
                         f"pairState values={outcomes}: outcome_unknown requires "
                         f"audit_only, and a reconciled write is not a pair")

    # -- 8. one terminal per turn, and it is the last word -----------------------
    terminals = {}
    for row in bundle.events(category="turn_terminal"):
        terminals.setdefault(row.get("turn_id"), []).append(row)
    duplicates = {key: len(value) for key, value in terminals.items() if len(value) > 1}
    checks.check("K9-one-terminal-per-turn", not duplicates,
                 f"turns with more than one terminal: {duplicates}")
    if expectations.get("expectTerminals") is not None and terminals:
        first = next(iter(terminals.values()))
        checks.eq("K9-terminal-count-matches-fixture", len(first),
                  int(expectations["expectTerminals"]))
    rows = bundle.turns()
    mismatched = []
    for row in rows:
        events = terminals.get(row["turn_id"]) or []
        if not events:
            mismatched.append(f"{row['turn_id']}: turns row without a terminal event")
            continue
        stated = events[0]["payload"].get("terminalState")
        if row.get("terminal_state") and row["terminal_state"] != stated:
            mismatched.append(f"{row['turn_id']}: turns={row['terminal_state']} "
                              f"event={stated}")
    checks.check("K9-turns-table-agrees-with-the-log", not mismatched,
                 f"{mismatched}")

    # -- 9. finalization is bounded ---------------------------------------------
    if expectations.get("finalizationAttemptsMax") is not None and terminals:
        first = next(iter(terminals.values()))[0]["payload"]
        attempts = first.get("finalizationAttempts")
        if attempts is None:
            payload_rounds = first.get("finalization")
            attempts = (payload_rounds or {}).get("attempts") if isinstance(payload_rounds, dict) else None
        checks.at_most("K10-finalization-bounded", attempts if attempts is not None else 0,
                       int(expectations["finalizationAttemptsMax"]))

    # -- 10. the restart itself did not spend a model call ----------------------
    resume = controls.get("resumeRecord") or {}
    checks.note(resumeRecord=resume)
    checks.eq("K8-recovery-made-no-model-call", resume.get("modelCallsOnRecovery"), 0)
    checks.eq("K8-recovery-reran-no-tool", resume.get("toolRerunsOnRecovery"), 0)

    # -- 11. after the reconcile, continuing is allowed and still does not replay -
    after = controls.get("continueAfterReconcile") or {}
    if expectations.get("humanAttestationRequired"):
        checks.check("K8-continue-allowed-after-reconcile", after.get("allowed") is True,
                     f"after the person answered, continuing must be allowed: {after!r}")
    final_ledger = bundle.ledger()
    checks.eq("K8-counter-unchanged-after-continuing",
              None if final_ledger is None else len(final_ledger), expected_count)

    artifact = expectations.get("artifactMustStayIdentical")
    if artifact:
        want = steps.get("final-inspect", {}).get("artifacts", {}).get(artifact)
        have = core.sha256_file(bundle.path("workspace", artifact)) \
            if bundle.path("workspace", artifact).is_file() else "absent"
        checks.eq(f"K10-artifact-untouched[{artifact}]", have, want)

    limits = core.limits(spec)
    checks.at_most("K11-requests-bounded", controls.get("totalModelRequests"),
                   limits["maxRequests"])
    return bundle


argument = core.required_argument


if __name__ == "__main__":
    sys.exit(core.run_verifier("T11", main))
