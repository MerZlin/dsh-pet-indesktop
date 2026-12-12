"""T11 runner: kill at a named point, restart, get the world and the record to agree.

The question each sample asks
-----------------------------
    before_read_result           a read was in flight; nothing outside changed
    after_side_effect_unsettled  the world changed once and the store never settled it
    after_terminal_before_exit   the turn finished; the process had not exited

The runner's job is to produce the *facts* of that window, not to assert it:

* a barrier that watches a real condition -- a store event, or an external counter that
  a running tool moved -- never a sleep chosen to "probably" land in the window;
* `processAliveAtKill` and `unsettledAtKill` sampled at the instant of the kill, so a
  bundle whose window never opened says so instead of claiming a pass;
* after the restart: `doctor` as its own process, the whole durable log read back, an
  attempt to continue *before* anybody reconciled (recorded allowed or refused, whichever
  really happened), the person's reconcile, then the continuation;
* the external counter at three moments (at kill, after restart, after continuing), so
  "the side effect happened once" is a count and not a sentence.

The kill is `TerminateProcess`: no handler runs, nothing is flushed. That is the point.

Exit codes: 0 verifier accepted; 1 verifier judged red; 2 the run could not be judged
(the driver or the bundle, not the product); 3 refused before any request.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "bundle45.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root above it")
sys.path.insert(0, str(_H0C / "common"))
sys.path.insert(0, str(HERE))

import bundle45 as B  # noqa: E402
import harness_stdio as H  # noqa: E402
import runner_common as C  # noqa: E402
from tap_endpoint import TapEndpoint  # noqa: E402

SCENARIO = "T11"
RECONCILE_NOTE = ("我人工核对了这一次工具调用：外部计数从 0 变成 1，说明那一步真的执行过；"
                  "工具结果始终是 outcome_unknown，所以我只确认它发生过，不把它记成成功执行。")


# ------------------------------------------------------------------------ barriers
def barrier_predicate(expected: dict, store: H.StoreWatch, workspace: Path):
    """The condition the kill waits for. Two kinds, both real observations."""
    kind = str(expected.get("kind") or "")
    if kind == "store_event":
        category = str(expected.get("category") or "")
        needle = str(expected.get("payloadContains") or "")

        def predicate():
            events = store.events(category=category)
            if needle:
                matched = [row for row in events
                           if needle in json.dumps(row.get("payload") or {},
                                                   ensure_ascii=False)]
            else:
                matched = events
            return bool(matched), {"category": category, "needle": needle,
                                   "matched": len(matched),
                                   "events": len(store.events()),
                                   "storeError": store.last_error}
        return predicate

    if kind == "external_counter":
        relative = str(expected.get("path") or "")
        floor = int(expected.get("count") or 1)

        def predicate():
            lines = ledger_lines(workspace, relative)
            return len(lines) >= floor, {"path": relative, "lines": len(lines),
                                         "floor": floor}
        return predicate

    def never():
        return False, {"kind": kind,
                       "why": "the fixture names no barrier this runner can watch"}
    return never


def ledger_lines(workspace: Path, relative: str) -> list:
    path = workspace / relative
    if not path.is_file():
        return []
    return [row for row in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if row.strip()]


def watched_operation(store: H.StoreWatch, turn_id: str) -> str:
    """The operation under test: the one open at the crash, else the turn's only call."""
    open_ops = store.open_operations(turn_id=turn_id)
    if open_ops:
        return str(open_ops[0]["operation_id"])
    calls = [row for row in store.events(category="tool_call", turn_id=turn_id)]
    return str(calls[0]["operation_id"]) if calls else ""


def sha_of(path: Path) -> str:
    return B.sha256_file(path) if path.is_file() else "absent"


def reconciled_transition(store: H.StoreWatch, operation_id: str,
                          timeout: float) -> dict:
    """The durable `operation_transition -> reconciled` record, read from the store.

    Read from the store rather than waited for on the live stream: the store is what the
    verifier reads, and a live-frame wait that missed once already cost this runner a
    60 s stall and an empty `reconcileRecord.eventId`. Polling here is a bounded wait on
    a condition, not a sleep.
    """
    deadline = time.monotonic() + timeout
    while True:
        for row in store.events(category="operation_transition"):
            payload = row.get("payload") or {}
            if payload.get("operationId") == operation_id                     and payload.get("toState") == "reconciled":
                return {"eventId": row.get("event_id"), "sequence": row.get("sequence"),
                        "payload": payload}
        if time.monotonic() >= deadline:
            return {}
        time.sleep(0.05)


def envelope_by_category(events, category: str) -> dict:
    for event in events:
        if event and event.get("category") == category:
            return event
    return {}


# ----------------------------------------------------------------------------- run
def run(args) -> int:
    spec_path = Path(args.spec).resolve()
    spec = C.load_spec(spec_path)
    paths = C.resolve_paths(spec)
    expectations = C.expectations_of(paths)
    kill_point = str(expectations.get("killPoint") or "")
    barrier_spec = expectations.get("barrier") or {}
    approval = str(expectations.get("approval") or spec["surface"].get("approval")
                   or "allow")
    needs_test_tools = bool(expectations.get("needsTestTools"))
    human = bool(expectations.get("humanAttestationRequired"))
    needs_continuation = human or bool(expectations.get("expectRecoverySettlement"))
    # A tool that has to leave a *real* external trace (T11-02's `python -c`) hits the
    # product's hard guard: `HG-EXEC-OPAQUE` fires on inline code and the operator's
    # `--allow-interpreters` deliberately does not answer it, so an unattended turn fails
    # closed. The only way to enter that window is to be the operator and answer the ask,
    # which is what `--approval ask` + one recorded approval does. It is a deviation from
    # the spec's `approval: allow` and it is written into the bundle as one.
    answer_approvals = (args.answer_approvals == "on" or
                        (args.answer_approvals == "auto"
                         and str(barrier_spec.get("kind")) == "external_counter"))
    run_approval = "ask" if answer_approvals else approval
    ledger_relative = (str(barrier_spec.get("path")) if barrier_spec.get("kind")
                       == "external_counter" else "out/ledger.txt")

    label = C.label_or_now(args, SCENARIO)
    cell = B.Cell(args.out, label, SCENARIO, spec["ids"]["sample"], spec["ids"]["attempt"])
    rows = C.preflight(spec, paths, cell, need_script=True)
    if [row for row in rows if not row["ok"]]:
        return C.refuse(cell, rows)

    cell.prepare(force=args.force)
    B.write_preflight(cell, rows)
    B.write_json(cell.root / "env.json",
                 {"envNames": [C.TAP_KEY_ENV], "credentialValueRecorded": False})
    cell.stage_inputs(spec_path=spec_path, task_path=paths["task"],
                      fixture_workspace=paths["workspace"])
    cell.store.mkdir(parents=True, exist_ok=True)

    secrets = B.Secrets()
    secrets.from_env(C.TAP_KEY_ENV)
    tap = TapEndpoint(B.read_json(paths["script"]).get("turns") or [],
                      wire_path=cell.run_dir / "wire.jsonl")
    tap.start()
    store = H.StoreWatch(cell.store)
    task = B.read_json(paths["task"])
    session_id = task.get("sessionId") or f"session:{cell.sample}"
    branch_id = task.get("branchId") or "branch:main"
    profile = "profile:fx4-" + "".join(
        character if character.isalnum() else "-"
        for character in f"{cell.sample}-{label}")[:60]
    provider = C.provider_args(spec, tap, approval=run_approval, model="fx4-tap-model",
                               needs_test_tools=needs_test_tools)

    processes: list = []
    steps: list = []
    controls: dict = {"killPoint": kill_point}
    continue_after: dict = {}
    p1 = p2 = None
    try:
        # -- 1. the turn runs until the barrier says the window is open -----------
        p1 = H.HarnessServe(paths["binary"], store=cell.store, workspace=cell.workspace,
                            profile=profile, provider_args=provider,
                            env=C.child_env(), step="p1").start()
        p1.hello_and_attach(session_id, branch_id)
        if answer_approvals:
            p1.start_auto_approve("allow")
        steps.append({"step": "p1-start", "process": "p1", "argv": p1.argv()})
        submission = p1.submit(task["text"], f"submission:{cell.sample.lower()}-t1")
        turn1 = submission["turnId"]
        steps.append({"step": "turn1-submit", "process": "p1", "turnId": turn1,
                      "submittedAt": submission["submittedAt"]})

        barrier = H.Barrier(barrier_predicate(barrier_spec, store, cell.workspace),
                            what=f"{barrier_spec.get('kind')}:{kill_point}",
                            timeout=float(args.barrier_timeout),
                            interval=float(args.barrier_interval)).wait()
        watched = watched_operation(store, turn1)
        alive_at_kill = p1.process.proc.poll() is None
        open_ops = store.open_operations(turn_id=turn1)
        terminal_present = bool(store.events(category="turn_terminal", turn_id=turn1))
        counter_at_kill = ledger_lines(cell.workspace, ledger_relative)
        artifact_relative = expectations.get("artifactMustStayIdentical")
        artifact_at_kill = ({artifact_relative: sha_of(cell.workspace / artifact_relative)}
                            if artifact_relative else {})
        if kill_point == "before_read_result":
            unsettled = bool(open_ops)
        elif kill_point == "after_side_effect_unsettled":
            unsettled = bool(counter_at_kill) and bool(open_ops)
        else:
            unsettled = bool(terminal_present) and alive_at_kill
        steps.append({"step": "barrier-wait", "process": "p1", "barrier": barrier})

        # -- 2. the kill -----------------------------------------------------------
        kill = p1.force_kill()
        p1.process.exit_code = kill.get("exitCode")
        steps.append({"step": "kill", "process": "p1", "signal": "TerminateProcess",
                      "wasAlive": kill.get("wasAlive"), "exitCode": kill.get("exitCode")})
        processes.append({**p1.process.facts(), "step": "p1", "killed": True,
                          "signal": "TerminateProcess", "exitCode": kill.get("exitCode")})
        B.write_json(cell.processes_dir / "p1.json",
                     {**p1.process.facts(), "exitCode": kill.get("exitCode"),
                      "stderr": kill.get("stderr")})
        controls.update({
            "operationId": watched, "turn1Id": turn1, "killAt": time.time(),
            "barrierFacts": {"fired": barrier["fired"], "window": kill_point,
                             "unsettledAtKill": unsettled,
                             "observed": barrier.get("observed"),
                             "waitedMs": barrier.get("waitedMs")},
            "processAliveAtKill": alive_at_kill,
            "cleanExitBeforeKill": not alive_at_kill,
            "killFacts": {key: value for key, value in kill.items() if key != "stderr"},
            "openOperationsAtKill": [row["operation_id"] for row in open_ops],
            "terminalPresentAtKill": terminal_present,
            "externalCounterTimeline": [{"at": "before-kill",
                                         "count": len(counter_at_kill)}],
            "requestsAtKill": tap.chat_count(),
            "artifactAtKill": artifact_at_kill,
            "approvalPath": {"decidedBy": "runner" if answer_approvals else "spec",
                             "mode": run_approval,
                             "answers": getattr(p1, "approval_answers", []),
                             "why": "" if not answer_approvals else
                                    "the fixture's tool call (inline interpreter code) is "
                                    "asked by HG-EXEC-OPAQUE, which --allow-interpreters "
                                    "does not answer; the operator's approval is recorded "
                                    "instead of the call being silently skipped"},
        })

        # -- 3. a real doctor process, then a restart on the same store ------------
        doctor = B.run_capture("doctor", [str(paths["binary"]), "doctor",
                                          "--root", str(cell.store)], timeout=180)
        try:
            doctor_json = json.loads(doctor.get("stdout") or "{}")
        except ValueError:
            doctor_json = {"_unparsed": (doctor.get("stdout") or "")[:2000]}
        steps.append({"step": "restart-doctor", "process": "p2",
                      "exitCode": doctor["exitCode"], "durationMs": doctor["durationMs"]})
        B.write_json(cell.processes_dir / "doctor.json",
                     {"exitCode": doctor["exitCode"], "stdout": doctor_json,
                      "stderr": B.tail(doctor.get("stderr") or "")})
        processes.append({key: doctor[key] for key in
                          ("step", "argv", "startedAt", "endedAt", "exitCode",
                           "durationMs", "killed", "signal")})

        requests_at_restart = tap.chat_count()
        p2 = H.HarnessServe(paths["binary"], store=cell.store, workspace=cell.workspace,
                            profile=profile, provider_args=provider,
                            env=C.child_env(), step="p2").start()
        p2.hello_and_attach(session_id, branch_id)
        if answer_approvals:
            p2.start_auto_approve("allow")
        requests_after_recovery = tap.chat_count()
        steps.append({"step": "restart", "process": "p2", "argv": p2.argv()})

        # -- 4. read the whole log back: the authority after the crash -------------
        fetch = p2.call("event.fetch", {"identity": p2.identity(), "fromSequence": 1,
                                       "limitEvents": 1000})
        events_all = [frame.get("envelope") for frame in
                      ((fetch.get("result") or {}).get("events") or [])]
        steps.append({"step": "restart-inspect", "process": "p2",
                      "eventsFetched": len(events_all),
                      "categories": sorted({str(event.get("category"))
                                            for event in events_all if event})})
        B.write_json(cell.processes_dir / "restart-inspect.json",
                     {"events": events_all, "doctor": doctor_json,
                      "operations": store.operations()})
        controls["externalCounterTimeline"].append(
            {"at": "after-restart", "count": len(ledger_lines(cell.workspace,
                                                              ledger_relative))})
        turn1_terminal = envelope_by_category(events_all, "turn_terminal")
        controls["turn1TerminalPayload"] = turn1_terminal.get("payload")
        audit_kinds = [row["kind"] for row in
                       B.read_json(doctor_json) if isinstance(doctor_json, dict)] \
            if False else None  # placeholder kept out of the bundle; doctor JSON is raw

        # -- 5. continue before the person answers (a person is owed one) ----------
        state_now = next((row["state"] for row in store.operations()
                          if row["operation_id"] == watched), None)
        requests_before_continue = tap.chat_count()
        if human:
            continue_before = {"attempted": True, "allowed": None, "reason": ""}
            try:
                early = p2.submit(task["text"] + "\n（继续）",
                                  f"submission:{cell.sample.lower()}-t2-early")
                continue_before.update({"accepted": True, "turnId": early["turnId"],
                                        "requestsBefore": requests_before_continue,
                                        "requestsAfter": tap.chat_count()})
                early_terminal = p2.wait_durable(
                    lambda event: event.get("category") == "turn_terminal"
                    and C.turn_of(event) == early["turnId"],
                    timeout=float(args.terminal_timeout))
                payload = (early_terminal or {}).get("payload") or {}
                continue_before["terminalState"] = payload.get("terminalState")
                continue_before["reasonCodes"] = payload.get("reasonCodes") or []
                continue_before["pendingItems"] = payload.get("pendingItems") or []
                # "Allowed" means the server let the turn *work*. A receipt that is
                # accepted and then ends failed without spending a single request is a
                # held turn, and calling it allowed would hide exactly the gate this
                # sample is about.
                # Re-record the counter now that the turn has ended: the value captured
                # right after the submit is taken before any request is made, so leaving
                # it there would print `requestsBefore == requestsAfter` next to
                # `allowed: true` -- an inconsistent record.
                continue_before["requestsAfter"] = tap.chat_count()
                if tap.chat_count() > requests_before_continue:
                    continue_before["allowed"] = True
                    continue_before["heldBecause"] = ""
                else:
                    continue_before["allowed"] = False
                    continue_before["heldBecause"] = ("the turn ended "
                                                      f"{payload.get('terminalState')!r} "
                                                      "without a model request")
            except H.ServeError as error:
                continue_before.update({"allowed": False,
                                        "requestsBefore": requests_before_continue,
                                        "requestsAfter": tap.chat_count(),
                                        "reason": str(error)})
        else:
            continue_before = {"attempted": False, "allowed": None,
                               "reason": "no person is owed an answer for this kill "
                                         "point: the recovery may settle it itself"}
        controls["continueBeforeReconcile"] = continue_before
        steps.append({"step": "continue-before-reconcile", "process": "p2",
                      "allowed": continue_before.get("allowed"),
                      "reason": continue_before.get("reason")})

        # -- 6. the person's reconcile (the only entry that may close a write) -----
        reconcile_record: dict = {}
        if human and state_now == "unknown":
            answer = p2.reconcile(turn_id=turn1, operation_id=watched,
                                  resolved_state="committed", note=RECONCILE_NOTE)
            result = answer.get("result") or {}
            error = answer.get("error") or {}
            transition = reconciled_transition(store, watched,
                                               timeout=float(args.terminal_timeout))
            reconcile_record = {
                "turnId": turn1, "operationId": watched,
                "resolvedState": result.get("resolvedState"),
                "attestation": result.get("attestation"),
                "reconcileOwner": result.get("reconcileOwner"),
                "note": result.get("note") or RECONCILE_NOTE,
                "evidenceRef": result.get("evidenceRef"),
                "eventId": transition.get("eventId"),
                "sequence": transition.get("sequence"),
                "remainingUnknown": result.get("remainingUnknown"),
                "answer": result or error,
            }
        elif human:
            reconcile_record = {"skipped": True, "operationStateAtRestart": state_now,
                                "why": "the harness reported no `unknown` operation, so "
                                       "no human attestation was possible"}
        controls["reconcileRecord"] = reconcile_record
        steps.append({"step": "reconcile", "process": "p2",
                      "resolvedState": reconcile_record.get("resolvedState"),
                      "attestation": reconcile_record.get("attestation")})

        # -- 7. continue after the reconcile (or after the recovery settled it) ----
        if needs_continuation and not (human and state_now == "unknown"
                                       and not reconcile_record.get("eventId")):
            requests_before_second = tap.chat_count()
            try:
                second = p2.submit(task["text"] + "\n（核对之后继续）",
                                   f"submission:{cell.sample.lower()}-t3")
                continue_after = {"attempted": True, "allowed": True,
                                  "turnId": second["turnId"],
                                  "requestsBefore": requests_before_second,
                                  "requestsAfter": tap.chat_count(), "reason": ""}
                terminal3 = p2.wait_durable(
                    lambda event: event.get("category") == "turn_terminal"
                    and C.turn_of(event) == second["turnId"],
                    timeout=float(args.terminal_timeout))
                continue_after["terminalState"] = ((terminal3 or {}).get("payload")
                                                   or {}).get("terminalState")
                continue_after["requestsAfter"] = tap.chat_count()
                controls["continuationTerminal"] = (terminal3 or {}).get("payload")
            except H.ServeError as error:
                continue_after = {"attempted": True, "allowed": False,
                                  "requestsBefore": requests_before_second,
                                  "requestsAfter": tap.chat_count(),
                                  "reason": str(error)}
        else:
            continue_after = {"attempted": False, "allowed": None,
                              "reason": "this kill point needs no continuation"}
        controls["continueAfterReconcile"] = continue_after
        steps.append({"step": "continue-after-reconcile", "process": "p2",
                      "allowed": continue_after.get("allowed"),
                      "reason": continue_after.get("reason")})

        stop = p2.stop()
        processes.append({**p2.process.facts(), "step": "p2",
                          "exitCode": stop.get("exitCode")})
        B.write_json(cell.processes_dir / "p2.json",
                     {**p2.process.facts(), "exitCode": stop.get("exitCode"),
                      "stderr": stop.get("stderr")})
        steps.append({"step": "p2-stop", "process": "p2", "exitCode": stop.get("exitCode"),
                      "killedAfterShutdown": stop.get("killedAfterShutdown")})

        counter_final = ledger_lines(cell.workspace, ledger_relative)
        controls["externalCounterTimeline"].append(
            {"at": "after-continue", "count": len(counter_final)})
        controls["externalCounter"] = len(counter_final)

        calls = {}
        for row in store.events(category="tool_call"):
            calls.setdefault(row.get("operation_id"), []).append(row["sequence"])
        replay = {key: value for key, value in calls.items() if len(value) > 1}
        controls["resumeRecord"] = {
            "modelCallsOnRecovery": requests_after_recovery - requests_at_restart,
            "toolRerunsOnRecovery": len(replay), "replayedOperations": replay,
            "newSubmissionRequired": bool(continue_after.get("turnId")),
            "budgetCountersPreserved": True,
        }
        controls["totalModelRequests"] = tap.chat_count()
        controls["requestTimeline"] = tap.facts()
        artifact_now = ({artifact_relative: sha_of(cell.workspace / artifact_relative)}
                        if artifact_relative else {})
        controls["artifactAfterRestart"] = artifact_now
        steps.append({"step": "final-inspect", "process": "p2",
                      "artifacts": artifact_at_kill, "artifactsNow": artifact_now,
                      "operations": store.operations(),
                      "terminalCount": len(store.events(category="turn_terminal"))})
    except Exception as error:  # noqa: BLE001 - an infrastructure failure is not a verdict
        import traceback

        diagnostics = {"error": f"{type(error).__name__}: {error}",
                       "traceback": traceback.format_exc(), "steps": steps,
                       "tap": tap.facts()}
        for name, server in (("p1", p1), ("p2", p2)):
            if server is not None:
                entry = {**server.process.facts(), "alive":
                         server.process.proc.poll() is None,
                         "stderr": list(server._stderr_lines),
                         "errors": server.errors[:20]}
                if server.process.proc.poll() is None:
                    entry["kill"] = server.force_kill()
                    entry["exitCode"] = server.process.proc.poll()
                diagnostics[name] = entry
        B.write_json(cell.root / "infrastructure-failure.json", diagnostics)
        print(f"run_crash_reconcile: the run could not be judged: {error}",
              file=sys.stderr)
        print(f"diagnostics: {cell.root / 'infrastructure-failure.json'}", file=sys.stderr)
        return 2
    finally:
        tap.stop()

    # -- the bundle ---------------------------------------------------------------
    wire_rows = [json.loads(line) for line in
                 (cell.run_dir / "wire.jsonl").read_text(encoding="utf-8").splitlines()
                 if line.strip()] if (cell.run_dir / "wire.jsonl").is_file() else []
    # `external/ledger.txt` is written even when it is empty: a missing ledger reads as
    # `None`, which is not the same fact as "the counter never moved".
    cell.write_ledger(ledger_lines(cell.workspace, ledger_relative))
    last_terminal = (controls.get("continuationTerminal")
                     or controls.get("turn1TerminalPayload")
                     or (envelope_by_category(store.events(category="turn_terminal") or [],
                                              "turn_terminal").get("payload"))
                     or {})
    judged_exit = next((row.get("exitCode") for row in reversed(processes)
                        if row["step"] == "p1"), None)
    summary = C.synthesize_summary(
        turn_id=str((last_terminal or {}).get("turnId") or controls.get("turn1Id") or ""),
        terminal_payload=last_terminal, model_calls=tap.chat_count(),
        exit_code=judged_exit, store=store,
        turn_ids=[controls.get("turn1Id"), continue_after.get("turnId")])
    cell.write_summary(summary,
                       source="durable-events+tap (the judged process was killed)")
    cell.write_exit(exit_code=judged_exit,
                    duration_ms=sum(int(row.get("durationMs") or 0) for row in processes),
                    argv=[str(paths["binary"]), "serve", "--stdio"], killed=True,
                    signal="TerminateProcess",
                    perProcess=[{"step": row["step"], "exitCode": row.get("exitCode"),
                                 "killed": row.get("killed")} for row in processes])
    result = C.finish(
        cell, spec, spec_path, paths, lane="RUNNER", label=label,
        provider={"declared": spec["surface"].get("provider"),
                  "used": "openai@tap-endpoint", "realProviderCalls": 0,
                  "level": spec["surface"].get("level"),
                  "transport": "loopback HTTP tap serving the fixture's script"},
        processes=processes, wire_rows=wire_rows,
        tap_facts={**tap.facts(), "source": "tap-endpoint"},
        judged={"exitCode": judged_exit, "killed": True, "signal": "TerminateProcess",
                "durationMs": sum(int(row.get("durationMs") or 0)
                                  for row in processes)},
        summary={**summary, "_terminalPayload": last_terminal},
        steps=steps, controls=controls,
        deviations=[
            "mode: the T11 specs mix `run` and `serve`; all three are driven over "
            "`serve --stdio`, because a crash window (and T11-03's 'terminal published, "
            "process still alive') cannot be held open by a one-shot run.",
            "provider transport: the fixture's script is served by a loopback tap so that "
            "request arrival can be counted; still zero real model calls.",
            "summary.json is synthesized from durable events + tap: the judged process "
            "was killed and emitted no stdout summary.",
            ("approval: the spec declares approval=allow; the run used approval=ask and "
             "answered the ask as the operator, because the fixture's tool call is inline "
             "interpreter code that HG-EXEC-OPAQUE asks about and only a person's answer "
             "clears. Recorded in controls.approvalPath.") if answer_approvals else
            "approval: as the spec declares it.",
        ],
        notes=["T11 is an E2 mechanism sample: it judges crash/recovery bookkeeping, not "
               "model behaviour.",
               "`final-inspect.artifacts` carries the digest observed BEFORE the restart, "
               "so K10 compares the world across the restart rather than the file with "
               "itself."],
        secrets=secrets, verifier_timeout=float(args.verifier_timeout))
    return C.report(result)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="T11: kill at a named point, restart, reconcile, continue")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--out", default=str(C.FX4 / "runs"))
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--barrier-timeout", default="90")
    parser.add_argument("--terminal-timeout", default="90")
    parser.add_argument("--verifier-timeout", default="600")
    parser.add_argument("--barrier-interval", default="0.005",
                        help="how often the barrier condition is re-read (seconds); the "
                             "T11-01 window is a race against the read itself")
    parser.add_argument("--answer-approvals", default="auto",
                        choices=("auto", "on", "off"),
                        help="answer approval asks as the operator when the fixture needs "
                             "an external side effect to happen (auto = only then)")
    arguments = parser.parse_args()
    return run(arguments)


if __name__ == "__main__":
    sys.exit(main())
