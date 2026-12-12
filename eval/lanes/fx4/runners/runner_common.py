"""What the four H0-D runners share: pins, preflight, provider wiring, the manifest.

The four runners differ only in *what they drive* (one shot, cancel+resume, kill+
reconcile, and fx1's scenario turn). Everything they must agree on lives here so that
"the same bundle" is a property of one file rather than a habit:

* the preflight that refuses **before** any request is sent (pins, binary, disk, stray
  processes, interpreter, approval agreement);
* the provider command line, including the loopback tap;
* the turn summariser for runs that have no stdout summary (a `serve` chain);
* the manifest assembly: run root, spec fingerprint, real exit codes, tap, usage,
  durations, leftover processes, verifier verdict, deviations, secret scan.

A runner that wants a different bundle field must add it here, which is the point.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "bundle45.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root above it")
if str(_H0C / "common") not in sys.path:
    sys.path.insert(0, str(_H0C / "common"))
if str(_H0C / "h0b") not in sys.path:
    sys.path.insert(0, str(_H0C / "h0b"))

import bundle45 as B  # noqa: E402

FX4 = Path(__file__).resolve().parent.parent
TAP_KEY_ENV = "FX4_TAP_KEY"
SUMMARY_KEYS = tuple(B.read_json(FX4 / "schema" / "harness-summary-keys.json"))


# --------------------------------------------------------------------------- specs
def load_spec(path) -> dict:
    return B.read_json(Path(path))


def resolve_paths(spec: dict) -> dict:
    """Every path a spec names, resolved once. Absent optional files stay absent."""
    surface = spec["surface"]
    fixture = Path(spec["fixture"]["source"])
    tasks = [Path(item) for item in (surface.get("tasks") or [])]
    return {"binary": Path(surface["binary"]),
            "fixture": fixture,
            "verifier": Path(spec["oracle"]["source"]),
            "task": Path(surface["task"]),
            "task2": Path(surface.get("task2") or ""),
            "script": Path(surface.get("script") or ""),
            "tasks": tasks,
            "workspace": fixture / "workspace",
            "expectations": fixture / "expectations.json"}


def expectations_of(paths: dict) -> dict:
    return B.read_json(paths["expectations"]) if paths["expectations"].is_file() else {}


# ------------------------------------------------------------------------ preflight
def preflight(spec: dict, paths: dict, cell: B.Cell, *, need_script: bool = True,
              need_task2: bool = False, extra_env_names=()) -> list:
    """Everything that must hold before a request is worth sending.

    A failure here is a refusal, not a verdict: nothing is executed, and the reason is
    recorded in `preflight.json` so the cell still says why it produced no bundle.
    """
    rows = []
    binary = paths["binary"]
    rows.append(B.preflight_row("binary-present", binary.is_file(), str(binary)))
    binary_fp = B.tree_digest(binary) if binary.is_file() else "absent"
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
    rows.append(B.preflight_row("task-present", paths["task"].is_file(), str(paths["task"])))
    if need_task2:
        rows.append(B.preflight_row("task2-present", paths["task2"].is_file(),
                                    str(paths["task2"])))
    if need_script:
        script_fp = B.sha256_file(paths["script"])
        rows.append(B.preflight_row(
            "script-present", paths["script"].is_file(), str(paths["script"])))
        rows.append(B.preflight_row(
            "script-pin", script_fp == spec["surface"].get("scriptFingerprint"),
            f"pinned {spec['surface'].get('scriptFingerprint')} actual {script_fp}"))
    rows.append(B.preflight_row("expectations-present", paths["expectations"].is_file(),
                                str(paths["expectations"])))
    free = B.disk_free_bytes(cell.out_root if cell.out_root.exists() else cell.out_root.parent)
    rows.append(B.preflight_row("disk-space", free < 0 or free >= B.SLACK_BYTES,
                                f"{free} bytes free (floor {B.SLACK_BYTES})"))
    existing = B.leftover_processes(str(cell.root))
    rows.append(B.preflight_row(
        "no-leftover-harness", not existing,
        f"{len(existing)} harness process(es) mention this cell already: "
        f"{[row.get('pid') for row in existing]}"))
    python = spec["criteria"][0]["argv"][0]
    rows.append(B.preflight_row("verifier-interpreter", Path(python).is_file(), python))
    expectations = expectations_of(paths)
    if expectations.get("approval") not in (None, spec["surface"].get("approval")):
        rows.append(B.preflight_row(
            "approval-agrees-with-the-fixture", False,
            f"fixture wants {expectations.get('approval')!r}, spec says "
            f"{spec['surface'].get('approval')!r}"))
    for name in extra_env_names:
        rows.append(B.preflight_row(f"env:{name}", True,
                                    "environment variable supplies this at run time; "
                                    "its value is never recorded"))
    return rows


def refuse(cell: B.Cell, rows) -> int:
    B.write_preflight(cell, rows)
    for row in rows:
        if not row["ok"]:
            print(f"preflight: {row['check']} failed: {row['detail']}", file=sys.stderr)
    print("refused before any request (environment/pin preflight failed)", file=sys.stderr)
    return 3


# ------------------------------------------------------------------------- provider
def provider_args(spec: dict, tap, *, approval: str, model: str = "fx4-tap-model",
                  needs_test_tools: bool = False, extra_flags=()) -> list:
    capabilities = spec["surface"].get("capabilities") or {}
    surface = spec["surface"]
    argv = ["--provider", "openai", "--model", model,
            "--base-url", tap.base_url, "--api-key-env", TAP_KEY_ENV,
            "--context-window", str(surface.get("contextWindow") or 131072),
            "--max-output-tokens", str(surface.get("maxOutputTokens") or 8192),
            "--capabilities", json.dumps({key: bool(value) for key, value in
                                          capabilities.items()}, ensure_ascii=False),
            "--approval", approval]
    for flag in list(surface.get("flags") or []) + list(extra_flags):
        if flag not in argv:
            argv.append(flag)
    if needs_test_tools:
        argv.append("--test-tools")
    return argv


def child_env(extra: dict | None = None) -> dict:
    """The child's environment: a placeholder "key" for the loopback tap, no real one.

    The tap ignores `Authorization`; the placeholder exists because the harness requires
    an `--api-key-env` name to exist. It is not a credential and is not recorded.
    """
    env = dict(os.environ)
    env[TAP_KEY_ENV] = "local-tap-placeholder-not-a-credential"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


def turn_of(event: dict) -> str:
    """The turn a durable envelope belongs to (`identity.turnId`, then the payload)."""
    identity = event.get("identity") or {}
    return str(identity.get("turnId") or (event.get("payload") or {}).get("turnId") or "")


# -------------------------------------------------------------------- turn summary
def synthesize_summary(*, turn_id, terminal_payload, model_calls, exit_code, store,
                       turn_ids) -> dict:
    """The 26-key record for a turn that has no stdout summary (any `serve` chain).

    Every value is read off the terminal event, the store or the tap. `_source` states
    that, because a synthesized record presented as stdout would be a fabrication.
    """
    payload = terminal_payload or {}
    usage = payload.get("usage") or {}
    requests = usage.get("requests") or []
    quiescence = payload.get("quiescence") or {}
    events = [row for row in store.events() if row.get("turn_id") in set(turn_ids)]
    summary = {
        "turnId": turn_id,
        "terminalState": payload.get("terminalState"),
        "reasonCodes": payload.get("reasonCodes") or [],
        "verificationId": payload.get("verificationId"),
        "answer": payload.get("answer") or "",
        "modelCalls": model_calls,
        "toolExecutions": len([row for row in events if row["category"] == "tool_call"]),
        "images": [],
        "partialResultsRef": payload.get("partialResultsRef"),
        "pendingItems": payload.get("pendingItems") or [],
        "rounds": int(payload.get("rounds") or len(requests) or model_calls),
        "finalizationAttempts": int(payload.get("finalizationAttempts") or 0),
        "tokensMeasured": sum(int((row.get("inputTokens") or 0))
                              + int((row.get("outputTokens") or 0))
                              for row in requests),
        "tokensEstimated": int(payload.get("tokensEstimated") or 0),
        "usageComplete": usage.get("usageComplete"),
        "usageMissingRequests": usage.get("missingRequestIds") or [],
        "requestUsage": requests,
        "finalizationRecords": payload.get("finalizationRecords") or [],
        "cancelResolution": payload.get("cancelResolution"),
        "cancelResolutionEventId": payload.get("cancelResolutionEventId"),
        "eventsWritten": len(events),
        "executionQuiescent": quiescence.get("executionQuiescent",
                                             payload.get("executionQuiescent")),
        "sideEffectUnknown": quiescence.get("sideEffectUnknown",
                                            payload.get("sideEffectUnknown")),
        "terminalEventId": payload.get("terminalEventId"),
        "terminalSequence": payload.get("terminalSequence"),
        "exitCode": exit_code,
    }
    missing = [key for key in SUMMARY_KEYS if key not in summary]
    if missing:
        raise SystemExit(f"the synthesized summary lacks {missing}")
    return summary


def _row_tokens(row: dict) -> tuple:
    """`(input, output)` from one ledger row, in either shape the emitter uses.

    A terminal event nests them (`row.usage.inputTokens`); the stdout summary's
    `requestUsage[]` rows carry the same object under `usage` as well, and the built
    bundles use the flat spelling. Reading one spelling only is how a real ledger ends up
    reported as "0 requests".
    """
    nested = row.get("usage") if isinstance(row.get("usage"), dict) else {}
    source = nested or row
    try:
        return int(source.get("inputTokens") or 0), int(source.get("outputTokens") or 0)
    except (TypeError, ValueError):
        return 0, 0


def usage_of(payload: dict) -> dict:
    """Usage as the run recorded it, with the place it was read from.

    W9 (`F7`): this used to read only `payload["usage"]["requests"]`, which the *stdout
    summary* does not have -- it carries `requestUsage` at the top level. Every real
    bundle therefore recorded `usage.terminal.requests = 0` while `usage.summary` and the
    per-turn ledger held a full account. A zero has to be a fact, so the shape that was
    read is recorded next to the numbers.
    """
    payload = payload or {}
    nested = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    if nested.get("requests") is not None:
        rows = list(nested.get("requests") or [])
        complete = nested.get("usageComplete")
        missing = list(nested.get("missingRequestIds") or [])
        source = "terminal event: terminal.usage.requests"
    else:
        rows = list(payload.get("requestUsage") or [])
        complete = payload.get("usageComplete")
        missing = list(payload.get("usageMissingRequests") or [])
        source = "stdout summary: summary.requestUsage (the per-request ledger)"
    totals = [_row_tokens(row) for row in rows]
    return {"requests": len(rows),
            "usageComplete": complete,
            "missingRequestIds": missing,
            "tokensMeasured": sum(pair[0] + pair[1] for pair in totals),
            "inputTokens": sum(pair[0] for pair in totals),
            "outputTokens": sum(pair[1] for pair in totals),
            "modelCalls": payload.get("modelCalls"),
            "source": source}


# ------------------------------------------------------------------------- manifest
def finish(cell: B.Cell, spec: dict, spec_path: Path, paths: dict, *, lane: str,
           label: str, provider: dict, processes, wire_rows, tap_facts, judged,
           summary: dict, steps, controls, deviations, notes, secrets: B.Secrets,
           verifier_timeout: float, extra_inputs=None) -> dict:
    """Write the remaining bundle parts, run the verifier, write the manifest."""
    models_rows = [{"n": index + 1, "method": "GET", "path": "/v1/models"}
                   for index in range(tap_facts.get("modelsRequests") or 0)]
    cell.write_wire(wire_rows, models_rows)
    cell.write_chain(steps)
    if controls is not None:
        cell.write_controls(controls)
    store_facts = cell.finalize_store()
    workspace_facts = cell.finalize_workspace()
    verifier = B.run_verifier(spec, cell, timeout=verifier_timeout)
    leftover = B.leftover_processes(str(cell.root))
    leaks = secrets.scan(cell.root)
    inputs = {"fixture": {"path": str(paths["fixture"]),
                          "pinned": spec["fixture"].get("fingerprint"),
                          "actual": B.tree_digest(paths["fixture"])},
              "verifier": {"path": str(paths["verifier"]),
                           "pinned": spec["oracle"].get("fingerprint"),
                           "actual": B.sha256_file(paths["verifier"])},
              "task": {"path": str(paths["task"]),
                       "pinned": spec["surface"].get("taskFingerprint"),
                       "actual": B.sha256_file(paths["task"])}}
    if paths["script"].is_file():
        inputs["script"] = {"path": str(paths["script"]),
                            "pinned": spec["surface"].get("scriptFingerprint"),
                            "actual": B.sha256_file(paths["script"])}
    inputs.update(extra_inputs or {})
    manifest = {
        "lane": lane, "scenario": spec["ids"]["scenario"], "sample": cell.sample,
        "attempt": cell.attempt, "label": label,
        "runRoot": str(cell.root), "runDir": str(cell.run_dir), "createdAt": B.now_iso(),
        "spec": {"path": str(spec_path), "sha256": B.sha256_file(spec_path),
                 "copied": str(cell.run_dir / "spec.json"),
                 "byteIdentical": B.sha256_file(spec_path)
                 == B.sha256_file(cell.run_dir / "spec.json")},
        "inputs": inputs,
        "provider": provider,
        "processes": processes,
        "judged": judged,
        "tap": {"path": str(cell.run_dir / "wire.jsonl"), "requests": len(wire_rows),
                "modelsRequests": len(models_rows),
                "source": tap_facts.get("source", "tap-endpoint")},
        "usage": {"terminal": usage_of(summary.get("_terminalPayload") or {}),
                  "summary": {"modelCalls": summary.get("modelCalls"),
                              "tokensMeasured": summary.get("tokensMeasured"),
                              "usageComplete": summary.get("usageComplete"),
                              "usageMissingRequests": summary.get("usageMissingRequests")},
                  "cost": "unknown: no price list is applied to this run"},
        "store": store_facts, "workspace": workspace_facts,
        "leftoverProcesses": leftover,
        "secretsLeaked": bool(leaks), "secretHits": leaks,
        "verifier": verifier,
        "deviations": list(deviations), "notes": list(notes),
    }
    B.write_manifest(cell, manifest)
    return {"sample": cell.sample, "label": label, "runRoot": str(cell.root),
            "judgedExitCode": judged.get("exitCode"),
            "tapRequests": len(wire_rows),
            "verifierExitCode": verifier["exitCode"],
            "verifierVerdict": verifier["verdict"],
            "verifierFailed": verifier["failed"],
            "missingParts": cell.missing_parts(),
            "leftoverProcesses": len(leftover)}


def label_or_now(args, scenario: str) -> str:
    return args.label or f"{scenario}-{time.strftime('%Y%m%dT%H%M%S')}"


def report(result: dict) -> int:
    print(json.dumps(result, ensure_ascii=False))
    code = result.get("verifierExitCode")
    return 0 if code == 0 else (1 if code == 1 else 2)
