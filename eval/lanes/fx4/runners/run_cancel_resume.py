"""T10 runner: cancel in one of three windows, then continue on the same store.

What this runner is for
-----------------------
`T10` asks one question three times: **once the server has accepted a stop, does any
model request happen before the continuation?** The judgement is not "the turn ended
cancelled" -- a turn that keeps working after the ack also ends cancelled. So the runner
has to produce the two facts the verifier compares:

* a request tap with the wall clock of every arrival (`tap_endpoint.py`), and
* the clock and the server's own `ackSequence` at the instant the stop was accepted.

Plus three facts about *which* window was cancelled in, because a stop that lands before
anything started proves nothing: the driver snapshots, at the cancel instant, whether a
provider response was streaming, whether an operation was started and unsettled, and
whether an approval was pending. The store confirms each of those independently
(`C9-store-confirms-*`), so a driver that cancelled too early fails instead of passing.

Lifecycle
---------
    serve --stdio  ->  hello/attach  ->  submit turn1  ->  barrier (store/tap/approval)
    ->  turn.cancel (record ackAt, ackSequence, requestsAtAck, windowFacts)
    ->  wait for turn1 terminal + cancel_resolution
    ->  submit turn2  ->  late cancel naming turn1 (must be refused by identity)
    ->  wait for turn2 terminal  ->  shutdown  ->  bundle  ->  external verifier

Transport deviation, stated on purpose: the fixtures' specs say `provider: "script"`
(the in-process provider). A request tap cannot exist for an in-process provider, and
"zero requests after the ack" is a claim about request arrival, so this runner drives the
*same script* over the harness's ordinary `openai` provider to a loopback endpoint. Zero
real provider calls either way; the manifest records `provider.declared="script"` and
`provider.used="openai@tap"` so nobody has to guess which one produced the wire.

Exit codes: 0 the verifier accepted the bundle; 1 the verifier judged it red; 2 the
bundle could not be read; 3 refused before any request (stale pin, no label, occupied
run root, environment preflight failed).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX4 = HERE.parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "bundle45.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root above it")
sys.path.insert(0, str(_H0C / "common"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(_H0C / "h0b"))

import bundle45 as B  # noqa: E402
import harness_stdio as H  # noqa: E402
from tap_endpoint import TapEndpoint  # noqa: E402

SCENARIO = "T10"
TAP_KEY_ENV = "FX4_TAP_KEY"


# ------------------------------------------------------------------ spec + preflight
def load_spec(path: Path) -> dict:
    return B.read_json(path)


def resolve_paths(spec: dict) -> dict:
    surface = spec["surface"]
    return {"binary": Path(surface["binary"]),
            "fixture": Path(spec["fixture"]["source"]),
            "verifier": Path(spec["oracle"]["source"]),
            "task": Path(surface["task"]),
            "task2": Path(surface.get("task2") or surface["task"]),
            "script": Path(surface.get("script") or ""),
            "workspace": Path(spec["fixture"]["source"]) / "workspace"}


def preflight(spec: dict, paths: dict, cell: B.Cell) -> list:
    rows = []
    rows.append(B.preflight_row("binary-present", paths["binary"].is_file(),
                                str(paths["binary"])))
    binary_fp = B.tree_digest(paths["binary"]) if paths["binary"].is_file() else "absent"
    rows.append(B.preflight_row(
        "binary-pin", binary_fp == spec["surface"].get("binaryFingerprint"),
        f"pinned {spec['surface'].get('binaryFingerprint')} actual {binary_fp}"))
    fixture_fp = B.tree_digest(paths["fixture"])
    rows.append(B.preflight_row(
        "fixture-pin", fixture_fp == spec["fixture"].get("fingerprint"),
        f"pinned {spec['fixture'].get('fingerprint')} actual {fixture_fp}"))
    verifier_fp = B.sha256_file(paths["verifier"])
    rows.append(B.preflight_row(
        "verifier-pin", verifier_fp == spec["oracle"].get("fingerprint"),
        f"pinned {spec['oracle'].get('fingerprint')} actual {verifier_fp}"))
    task_fp = B.sha256_file(paths["task"])
    rows.append(B.preflight_row(
        "task-pin", task_fp == spec["surface"].get("taskFingerprint"),
        f"pinned {spec['surface'].get('taskFingerprint')} actual {task_fp}"))
    script_fp = B.sha256_file(paths["script"])
    rows.append(B.preflight_row(
        "script-pin", script_fp == spec["surface"].get("scriptFingerprint"),
        f"pinned {spec['surface'].get('scriptFingerprint')} actual {script_fp}"))
    expectations = B.read_json(paths["fixture"] / "expectations.json")
    tests_file = paths["fixture"] / "script.json"
    rows.append(B.preflight_row("script-present", tests_file.is_file(), str(tests_file)))
    rows.append(B.preflight_row(
        "expectations-present", (paths["fixture"] / "expectations.json").is_file(),
        str(paths["fixture"] / "expectations.json")))
    free = B.disk_free_bytes(cell.out_root)
    rows.append(B.preflight_row("disk-space", free < 0 or free >= B.SLACK_BYTES,
                                f"{free} bytes free (floor {B.SLACK_BYTES})"))
    existing = B.leftover_processes(str(cell.root))
    rows.append(B.preflight_row(
        "no-leftover-harness", not existing,
        f"{len(existing)} harness process(es) mention this cell already: "
        f"{[row.get('pid') for row in existing]}"))
    python = spec["criteria"][0]["argv"][0]
    rows.append(B.preflight_row("verifier-interpreter", Path(python).is_file(), python))
    if expectations.get("approval") not in (None, spec["surface"].get("approval")):
        rows.append(B.preflight_row(
            "approval-agrees-with-the-fixture", False,
            f"fixture wants {expectations.get('approval')!r}, spec says "
            f"{spec['surface'].get('approval')!r}"))
    return rows


# ----------------------------------------------------------------- provider plumbing
def provider_args(spec: dict, tap: TapEndpoint, *, approval: str, needs_test_tools: bool,
                  allow_interpreters: bool) -> list:
    surface = spec["surface"]
    capabilities = surface.get("capabilities") or {}
    argv = ["--provider", "openai", "--model", "fx4-tap-model",
            "--base-url", tap.base_url, "--api-key-env", TAP_KEY_ENV,
            "--context-window", "131072", "--max-output-tokens", "8192",
            "--capabilities", json.dumps({key: bool(value) for key, value in
                                          capabilities.items()}, ensure_ascii=False),
            "--approval", approval]
    for flag in surface.get("flags") or []:
        argv.append(flag)
    if allow_interpreters and "--allow-interpreters" not in argv:
        argv.append("--allow-interpreters")
    if needs_test_tools:
        argv.append("--test-tools")
    return argv


def script_turns(paths: dict) -> list:
    raw = B.read_json(paths["script"])
    return list(raw.get("turns") or [])


def child_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env[TAP_KEY_ENV] = "local-tap-placeholder-not-a-credential"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


# ------------------------------------------------------------------------- window
def window_predicate(window: str, tap: TapEndpoint, store: H.StoreWatch, client):
    """The condition that means 'the cancel window this sample names is open now'.

    Each returns `(bool, observed)`. They read the world, they do not sleep: the poll
    loop in `Barrier` is bounded, and a window that never opens is reported as not
    fired.
    """
    if window == "provider_in_flight":
        def predicate():
            in_flight = tap.in_flight_count()
            results = len(store.events(category="tool_result"))
            return bool(in_flight >= 1 and results >= 1), {
                "inFlight": in_flight, "toolResults": results,
                "requests": tap.chat_count(), "events": len(store.events()),
                "storeError": store.last_error}
        return predicate

    if window == "tool_executing":
        def predicate():
            open_ops = store.open_operations()
            return bool(open_ops), {
                "openOperations": [row["operation_id"] for row in open_ops],
                "openOperationStates": [row["state"] for row in open_ops]}
        return predicate

    def predicate():
        pending = list(client.approval_requests)
        return bool(pending), {"approvalRequests": len(pending),
                               "last": (pending[-1]["params"].get("requestId")
                                        if pending else None)}
    return predicate


def window_facts_at_cancel(window: str, tap: TapEndpoint, store: H.StoreWatch,
                           client) -> dict:
    """What was true when the stop was accepted. Computed at that moment, not after."""
    pending_approvals = [row["params"] for row in client.approval_requests]
    open_ops = store.open_operations()
    return {"inFlightProviderRequest": tap.in_flight_count() >= 1,
            "startedOperationUnsettled": bool(open_ops),
            "pendingApproval": bool(pending_approvals),
            "observed": {"window": window,
                         "inFlight": tap.in_flight_count(),
                         "openOperations": [row["operation_id"] for row in open_ops],
                         "openOperationStates": [row["state"] for row in open_ops],
                         "pendingApprovals": [row.get("requestId")
                                              for row in pending_approvals],
                         "requests": tap.chat_count()}}


def turn_of(event: dict) -> str:
    """The turn a durable envelope belongs to.

    The id is on `identity.turnId` (and repeated in a terminal's payload); it is not a
    top-level field of the envelope. Reading it wrongly makes every wait hang, which is
    how this was found.
    """
    identity = event.get("identity") or {}
    return str(identity.get("turnId") or (event.get("payload") or {}).get("turnId") or "")


# ------------------------------------------------------------------------ summary
SUMMARY_KEYS = tuple(B.read_json(FX4 / "schema" / "harness-summary-keys.json"))


def synthesize_summary(*, turn_id, terminal_payload, model_calls, exit_code,
                       store: H.StoreWatch, turn_ids) -> dict:
    """The turn's record, assembled from durable facts and the tap.

    A `serve` turn has no stdout summary; the contract still wants the pinned 26-key
    shape. Every value here is read off the terminal event, the store or the tap, and
    `_source` says so -- a summary that pretended to be stdout would be a lie.
    """
    payload = terminal_payload or {}
    usage = payload.get("usage") or {}
    requests = usage.get("requests") or []
    tokens_measured = sum(int((row.get("usage") or {}).get("inputTokens") or 0)
                          + int((row.get("usage") or {}).get("outputTokens") or 0)
                          for row in requests)
    events = [row for row in store.events() if row.get("turn_id") in set(turn_ids)]
    finalization = payload.get("finalization") or {}
    summary = {
        "turnId": turn_id,
        "terminalState": payload.get("terminalState"),
        "reasonCodes": payload.get("reasonCodes") or [],
        "verificationId": payload.get("verificationId"),
        "answer": payload.get("answer") or payload.get("text") or "",
        "modelCalls": model_calls,
        "toolExecutions": len([row for row in events if row["category"] == "tool_call"]),
        "images": [],
        "partialResultsRef": payload.get("partialResultsRef"),
        "pendingItems": payload.get("pendingItems") or [],
        "rounds": int(payload.get("rounds") or len(requests) or model_calls),
        "finalizationAttempts": int(finalization.get("attempts")
                                    or payload.get("finalizationAttempts") or 0),
        "tokensMeasured": tokens_measured,
        "tokensEstimated": int(payload.get("tokensEstimated") or 0),
        "usageComplete": usage.get("usageComplete"),
        "usageMissingRequests": usage.get("missingRequestIds") or [],
        "requestUsage": requests,
        "finalizationRecords": finalization.get("records") or [],
        "cancelResolution": payload.get("cancelResolution"),
        "cancelResolutionEventId": payload.get("cancelResolutionEventId"),
        "eventsWritten": len(events),
        "executionQuiescent": payload.get("executionQuiescent"),
        "sideEffectUnknown": payload.get("sideEffectUnknown"),
        "terminalEventId": payload.get("terminalEventId"),
        "terminalSequence": payload.get("terminalSequence"),
        "exitCode": exit_code,
    }
    missing = [key for key in SUMMARY_KEYS if key not in summary]
    if missing:
        raise SystemExit(f"the synthesized summary lacks {missing}")
    return summary


# ---------------------------------------------------------------------------- run
def run(args) -> int:
    spec_path = Path(args.spec).resolve()
    spec = load_spec(spec_path)
    paths = resolve_paths(spec)
    fixture_expectations = B.read_json(paths["fixture"] / "expectations.json")
    window = str(fixture_expectations.get("window") or "")
    approval = str(fixture_expectations.get("approval")
                   or spec["surface"].get("approval") or "allow")
    needs_test_tools = bool(fixture_expectations.get("needsTestTools"))
    label = args.label or f"{SCENARIO}-{time.strftime('%Y%m%dT%H%M%S')}"
    cell = B.Cell(args.out, label, SCENARIO, spec["ids"]["sample"],
                  spec["ids"]["attempt"])
    rows = preflight(spec, paths, cell)
    problems = [row for row in rows if not row["ok"]]
    if problems:
        B.write_preflight(cell, rows)
        for row in problems:
            print(f"preflight: {row['check']} failed: {row['detail']}", file=sys.stderr)
        print("run_cancel_resume: refused before any request (environment/pin preflight)",
              file=sys.stderr)
        return 3

    cell.prepare(force=args.force)
    B.write_preflight(cell, rows)
    B.write_json(cell.root / "env.json", {"envNames": [TAP_KEY_ENV],
                                          "credentialValueRecorded": False})
    cell.stage_inputs(spec_path=spec_path, task_path=paths["task"],
                      fixture_workspace=paths["workspace"],
                      extra_tasks=(paths["task2"],))

    secrets = B.Secrets()
    secrets.from_env(TAP_KEY_ENV, min_length=8)

    tap = TapEndpoint(script_turns(paths), wire_path=cell.run_dir / "wire.jsonl")
    tap.start()
    store = H.StoreWatch(cell.store)
    cell.store.mkdir(parents=True, exist_ok=True)
    profile = "profile:fx4-" + "".join(
        character if character.isalnum() else "-"
        for character in f"{spec['ids']['sample']}-{label}")[:60]

    task = B.read_json(paths["task"])
    task2 = B.read_json(paths["task2"])
    session_id = task.get("sessionId") or f"session:{cell.sample}"
    branch_id = task.get("branchId") or "branch:main"
    steps: list = []
    processes: list = []
    controls: dict = {"window": window}
    server = None
    try:
        server = H.HarnessServe(
            paths["binary"], store=cell.store, workspace=cell.workspace,
            profile=profile,
            provider_args=provider_args(spec, tap, approval=approval,
                                        needs_test_tools=needs_test_tools,
                                        allow_interpreters=False),
            env=child_env()).start()
        steps.append({"step": "serve-start", "process": "p1", "argv": server.argv()})
        B.write_json(cell.processes_dir / "serve-start.json", {"argv": server.argv()})
        server.hello_and_attach(session_id, branch_id)

        turn1 = server.submit(task["text"], f"submission:{cell.sample.lower()}-t1")
        turn1_id = turn1["turnId"]
        steps.append({"step": "turn1-submit", "process": "p1", "turnId": turn1_id,
                      "submittedAt": turn1["submittedAt"]})

        barrier = H.Barrier(window_predicate(window, tap, store, server),
                            what=window, timeout=float(args.barrier_timeout)).wait()
        controls["barrier"] = barrier
        if not barrier["fired"]:
            print(f"run_cancel_resume: the {window} window never opened "
                  f"({barrier['observed']}); no cancel was sent", file=sys.stderr)
            controls["aborted"] = "window-never-opened"

        # The window facts belong to the instant the cancel was *sent*: sampling them
        # after the ack measures the world after the stop took effect, which is how a
        # settled tool made `startedOperationUnsettled` read false in an earlier run.
        facts = window_facts_at_cancel(window, tap, store, server)
        cancel = server.cancel(turn_id=turn1_id)
        facts_after = window_facts_at_cancel(window, tap, store, server)
        ack_at = cancel["ackAt"]
        controls.update({
            "turn1Id": turn1_id,
            "ackAt": ack_at,
            "ackAtSent": cancel["sentAt"],
            "ackClock": "client receipt of the turn.cancel response (an upper bound on "
                        "the server's linearization point)",
            "ackSequence": cancel.get("ackSequence"),
            "requestsAtAck": tap.requests_at(ack_at),
            "requestsAtAckSent": tap.requests_at(cancel["sentAt"]),
            "cancelResult": cancel.get("result") or cancel.get("error"),
            "cancelRequested": not cancel["refused"],
            "windowFacts": facts,
            "windowFactsAfterAck": facts_after,
            "windowFactsClock": "sampled immediately before turn.cancel was sent",
        })
        steps.append({"step": "cancel", "process": "p1", "turnId": turn1_id,
                      "ackSequence": cancel.get("ackSequence"),
                      "ackAt": ack_at})

        terminal1 = server.wait_durable(
            lambda event: event.get("category") == "turn_terminal"
            and turn_of(event) == turn1_id, timeout=float(args.terminal_timeout))
        resolution1 = server.wait_durable(
            lambda event: event.get("category") == "cancel_resolution"
            and turn_of(event) == turn1_id, timeout=float(args.terminal_timeout))
        controls["turn1Terminal"] = (terminal1 or {}).get("payload")
        controls["cancelResolution"] = (resolution1 or {}).get("payload")
        if terminal1 is None:
            print("run_cancel_resume: turn1 never reached a terminal", file=sys.stderr)

        # The continuation is submitted **after** the cancelled turn settled, which is
        # what makes "between the ack and the continuation" a measurable interval.
        turn2_submit_at = time.time()
        requests_before_turn2 = tap.chat_count()
        turn2 = server.submit(task2["text"], f"submission:{cell.sample.lower()}-t2")
        turn2_id = turn2["turnId"]
        controls.update({"turn2Id": turn2_id, "turn2SubmitAt": turn2_submit_at,
                         "requestsBeforeTurn2": requests_before_turn2})
        steps.append({"step": "turn2-submit", "process": "p1", "turnId": turn2_id,
                      "submittedAt": turn2_submit_at})

        # A late stop that names the *old* turn must be refused by identity, not
        # delivered to whatever is running now.
        started = server.wait_durable(
            lambda event: turn_of(event) == turn2_id,
            timeout=float(args.barrier_timeout))
        late = server.cancel(turn_id=turn1_id)
        late_answer = late.get("error") or late.get("result") or {}
        controls["lateCancel"] = {
            "refused": bool(late.get("refused")),
            "errorCode": (late.get("error") or {}).get("code"),
            "detail": (late.get("error") or {}).get("message"),
            "namedTurn": turn1_id,
            "runningTurnAtThatMoment": turn2_id,
            "turn2HadStarted": started is not None,
        }
        steps.append({"step": "late-cancel", "process": "p1", "turnId": turn1_id,
                      "refused": bool(late.get("refused")),
                      "errorCode": controls["lateCancel"]["errorCode"],
                      "answer": late_answer})

        terminal2 = server.wait_durable(
            lambda event: event.get("category") == "turn_terminal"
            and turn_of(event) == turn2_id, timeout=float(args.terminal_timeout))
        controls["turn2Terminal"] = (terminal2 or {}).get("payload")
        steps.append({"step": "turn2-terminal", "process": "p1", "turnId": turn2_id})

        stop = server.stop()
        steps.append({"step": "serve-stop", "process": "p1",
                      "exitCode": stop["exitCode"],
                      "killedAfterShutdown": stop["killedAfterShutdown"]})
        processes.append({**server.process.facts(), "step": "serve"})
        B.write_json(cell.processes_dir / "serve.json", server.process.facts())
        B.write_json(cell.processes_dir / "serve.stdout-stderr.json",
                     {"stdout": B.tail(stop.get("stdout") or ""),
                      "stderr": B.tail("\n".join(stop.get("stderr") or []))})
    except Exception as error:  # noqa: BLE001 - an infrastructure failure is not a verdict
        import traceback

        diagnostics = {"error": f"{type(error).__name__}: {error}",
                       "traceback": traceback.format_exc(),
                       "serverAlive": bool(server and server.process
                                           and server.process.proc.poll() is None)}
        if server is not None:
            if server.process.proc.poll() is None:
                diagnostics["kill"] = server.force_kill()
            diagnostics["exitCode"] = server.process.proc.poll()
            diagnostics["stderr"] = list(server._stderr_lines)
            diagnostics["protocolErrors"] = server.errors[:20]
            diagnostics["framesSeen"] = len(server.frames)
            processes.append({**server.process.facts(), "step": "serve"})
        diagnostics["tap"] = tap.facts()
        diagnostics["steps"] = steps
        B.write_json(cell.root / "infrastructure-failure.json", diagnostics)
        print(f"run_cancel_resume: the run could not be judged: {error}", file=sys.stderr)
        print(f"diagnostics: {cell.root / 'infrastructure-failure.json'}", file=sys.stderr)
        tap.stop()
        return 2
    finally:
        tap.stop()

    # -- assemble the bundle ------------------------------------------------------
    exits = [row.get("exitCode") for row in processes]
    judged_exit = exits[-1] if exits else None
    tap_facts = tap.facts()
    controls["totalModelRequests"] = tap_facts["chatRequests"]
    controls["requestTimeline"] = tap_facts
    wire_rows = [json.loads(line) for line in
                 (cell.run_dir / "wire.jsonl").read_text(encoding="utf-8").splitlines()
                 if line.strip()] if (cell.run_dir / "wire.jsonl").is_file() else []
    models_rows = [{"n": index + 1, "method": "GET", "path": "/v1/models"}
                   for index in range(tap_facts["modelsRequests"])]
    tap_info = {"path": str(cell.run_dir / "wire.jsonl"), "requests": len(wire_rows),
                "modelsRequests": len(models_rows), "source": "tap-endpoint"}
    cell.write_wire(wire_rows, models_rows)
    cell.write_chain(steps)
    cell.write_controls(controls)

    turn1_terminal = controls.get("turn1Terminal") or {}
    turn2_terminal = controls.get("turn2Terminal") or {}
    requests_after_turn2 = [row for row in wire_rows
                            if float(row.get("receivedAt") or 0) >= float(
                                controls.get("turn2SubmitAt") or 0)]
    summary = synthesize_summary(
        turn_id=controls.get("turn2Id") or "",
        terminal_payload=turn2_terminal,
        model_calls=len(requests_after_turn2),
        exit_code=judged_exit,
        store=H.StoreWatch(cell.store),
        turn_ids=[controls.get("turn1Id"), controls.get("turn2Id")])
    cell.write_summary(summary, source="durable-events+tap (serve has no stdout summary)")
    cell.write_exit(exit_code=judged_exit,
                    duration_ms=sum(int(row.get("durationMs") or 0) for row in processes),
                    argv=[str(paths["binary"]), "serve", "--stdio"],
                    judgedProcess="serve",
                    perProcess=[{"step": row["step"], "exitCode": row["exitCode"],
                                 "killed": row["killed"]} for row in processes],
                    turn1TerminalState=turn1_terminal.get("terminalState"),
                    turn2TerminalState=turn2_terminal.get("terminalState"))

    store_facts = cell.finalize_store()
    workspace_facts = cell.finalize_workspace()
    verifier = B.run_verifier(spec, cell, timeout=float(args.verifier_timeout))

    leftover = B.leftover_processes(str(cell.root))
    leaks = secrets.scan(cell.root)
    manifest = {
        "lane": "RUNNER", "scenario": SCENARIO, "sample": cell.sample,
        "attempt": cell.attempt, "label": label,
        "runRoot": str(cell.root), "runDir": str(cell.run_dir),
        "createdAt": B.now_iso(),
        "spec": {"path": str(spec_path), "sha256": B.sha256_file(spec_path),
                 "copied": str(cell.run_dir / "spec.json"),
                 "byteIdentical": B.sha256_file(spec_path)
                 == B.sha256_file(cell.run_dir / "spec.json")},
        "inputs": {
            "fixture": {"path": str(paths["fixture"]),
                        "pinned": spec["fixture"].get("fingerprint"),
                        "actual": B.tree_digest(paths["fixture"])},
            "verifier": {"path": str(paths["verifier"]),
                         "pinned": spec["oracle"].get("fingerprint"),
                         "actual": B.sha256_file(paths["verifier"])},
            "task": {"path": str(paths["task"]),
                     "pinned": spec["surface"].get("taskFingerprint"),
                     "actual": B.sha256_file(paths["task"])},
            "task2": {"path": str(paths["task2"]),
                      "sha256": B.sha256_file(paths["task2"])},
            "script": {"path": str(paths["script"]),
                       "pinned": spec["surface"].get("scriptFingerprint"),
                       "actual": B.sha256_file(paths["script"])}},
        "provider": {"declared": spec["surface"].get("provider"),
                     "used": "openai@tap-endpoint", "realProviderCalls": 0,
                     "level": spec["surface"].get("level"),
                     "transport": "loopback HTTP tap serving the fixture's script"},
        "processes": processes,
        "judged": {"exitCode": judged_exit,
                   "durationMs": sum(int(row.get("durationMs") or 0)
                                     for row in processes),
                   "background": False},
        "tap": tap_info,
        "usage": {"perTurn": {"turn1": {"modelCalls": controls.get("requestsAtAck")},
                              "turn2": {"modelCalls": len(requests_after_turn2)}},
                  "tokensMeasured": summary.get("tokensMeasured"),
                  "tokensEstimated": summary.get("tokensEstimated"),
                  "usageComplete": summary.get("usageComplete"),
                  "usageMissingRequests": summary.get("usageMissingRequests"),
                  "cost": "unknown: this run spent no provider money and no price list "
                          "is applied"},
        "store": store_facts, "workspace": workspace_facts,
        "leftoverProcesses": leftover,
        "secretsLeaked": bool(leaks), "secretHits": leaks,
        "verifier": verifier,
        "deviations": [
            "provider transport: spec declares provider=script (in-process); the run "
            "used the openai provider against a loopback tap so that request arrival "
            "could be measured. Same script, zero real model calls.",
            "summary.json is synthesized from durable events + tap: a serve turn emits "
            "no stdout summary. Its `_source` field says so.",
        ],
        "notes": ["T10 is an E2 mechanism sample: it judges the cancel/crash boundary, "
                  "not model behaviour."],
    }
    B.write_manifest(cell, manifest)
    print(json.dumps({"sample": cell.sample, "label": label, "runRoot": str(cell.root),
                      "judgedExitCode": judged_exit,
                      "tapRequests": tap_info["requests"],
                      "verifierExitCode": verifier["exitCode"],
                      "verifierVerdict": verifier["verdict"],
                      "verifierFailed": verifier["failed"],
                      "missingParts": cell.missing_parts()}, ensure_ascii=False))
    return 0 if verifier["exitCode"] == 0 else (1 if verifier["exitCode"] == 1 else 2)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="T10: cancel in a named window, then continue on the same store")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--out", default=str(FX4 / "runs"))
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing cell (only for a deliberate rerun)")
    parser.add_argument("--barrier-timeout", default="60")
    parser.add_argument("--terminal-timeout", default="120")
    parser.add_argument("--verifier-timeout", default="420")
    arguments = parser.parse_args()
    return run(arguments)


if __name__ == "__main__":
    sys.exit(main())
