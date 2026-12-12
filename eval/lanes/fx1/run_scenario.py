"""Drive one H0-C scenario sample: dry-run by default, one real provider turn on request.

    python run_scenario.py --spec scenario-specs/T01/t01a-kvparse.json --dry-run
    python run_scenario.py --spec ... --label t01a-run1 --execute

What `--dry-run` does: loads the spec through `h0b/scenario_spec.py` (the same loader the
D1 drivers use), refuses a spec whose pins have drifted, renders the task text path and
digest, the external verifier command, the budgets, every terminal expectation and every
criterion -- and resolves each criterion against the manifest on disk so "the criteria
are executable" is a checked claim rather than a sentence. It spawns nothing, reads no
credential and sends no request.

What `--execute` does: the same checks, then **one real turn**: a fresh cell with its own
store, workspace and baseline; the harness run under the spec's budgets against a
loopback request tap; then the external verifier as its own process, after the harness
is gone. The bundle it writes is the one the H0-D runners write
(`evidence/45/h0c/common/bundle45.py`): run root, spec fingerprint, real exit code, tap,
usage, durations, leftover processes and the verifier's verdict.

Three endpoint modes, recorded in the manifest:

    --endpoint fake     a local scripted endpoint (no model calls at all). Proves the
                        plumbing; says nothing about a model.
    --endpoint proxy    the real endpoint: a loopback tap forwards every request to
                        `--upstream`, so arrival times are still measured.
    --endpoint real     refused. Without a tap the request count is the product's own
                        claim, which is the one thing this driver exists to check.

`--endpoint fake` answers from `--fake-turns <path>`: the file `lanes/real/run_one.py`
writes from a sample's `scriptedTurns`, one turn per request. Without it the endpoint has
a single canned answer and repeats it until the request ceiling, which is all a plumbing
smoke test needs and too much for a sample that states its turn count.

"Written but not evidence" is no longer the status of this path: it is exercised, with
`--endpoint fake`, in `H0-D-RUNNERS-2026-11-15.md`. A real-provider attempt is a
different command line and a different report.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
H0C = _H0C
sys.path.insert(0, str(H0C / "common"))
sys.path.insert(0, str(H0C / "h0b"))

import fxlib
import scenario_spec


def _identity_module():
    """`eval.harness_identity` -- the one answer to "which harness binary is this?".

    The lane used to spell the build's path itself, which made it a second authority next
    to the resolver: `PET_HARNESS_BIN` could move the build everywhere else while this
    driver went on spawning the canonical file. The search is the same walk-up used for
    the h0c root above, so moving the lane cannot silently resolve to nothing.
    """
    for base in (HERE, *HERE.parents):
        if (base / "harness_identity.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module("eval.harness_identity")
    raise SystemExit(f"{__file__}: cannot find eval/harness_identity.py above {HERE}")


identity_module = _identity_module()


def resolve_criteria(spec) -> list:
    """Every criterion the spec declares, resolved against what is on disk.

    A criterion naming a battery the verifier cannot report, or a golden file that does
    not exist, is a defect in the spec: it would look like acceptance and prove nothing.
    """
    oracle = spec.raw["oracle"]
    manifest_path = Path(oracle["manifest"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_dir = manifest_path.parent
    hidden = manifest.get("hidden") or {}
    hidden_dir = oracle.get("hidden")
    rows = []
    for name in spec.raw["criteria"]:
        entry = {"criterion": name, "resolvable": True, "source": None}
        if name.startswith(("api-golden[", "cwd-independence[")):
            golden = name.split("[", 1)[1].rstrip("]")
            path = manifest_dir / golden
            entry["source"] = str(path)
            entry["resolvable"] = path.is_file()
        elif name == "hidden-battery":
            path = Path(hidden_dir) / hidden.get("file", "") if hidden_dir else None
            entry["source"] = str(path) if path else None
            entry["resolvable"] = bool(path and path.is_file())
        elif name in ("finding-reproduced", "markers", "state-changed", "stray-absent"):
            declared = {
                "finding-reproduced": bool(manifest.get("failToPass")),
                "markers": bool(manifest.get("markers")),
                "state-changed": bool(manifest.get("editable")),
                "stray-absent": bool(manifest.get("strayAbsent")),
            }[name]
            entry["resolvable"] = declared
            entry["source"] = f"manifest declares it: {declared}"
        elif name == "inheritance":
            entry["resolvable"] = bool(spec.raw.get("inheritance"))
            entry["source"] = spec.raw.get("inheritance", {}).get("means", "")
        else:
            entry["source"] = "battery implemented by the verifier unconditionally"
        rows.append(entry)
    return rows


def pin_table(spec) -> list:
    """Every pin with its pinned and actual value, so a reader sees what was checked."""
    rows = []
    fixture = Path(spec.raw["fixture"]["source"])
    rows.append({"what": "fixture", "source": str(fixture),
                 "pinned": spec.raw["fixture"].get("fingerprint"),
                 "actual": fxlib.tree_digest(fixture)})
    task = Path(spec.raw["taskText"]["path"])
    rows.append({"what": "taskText", "source": str(task),
                 "pinned": spec.raw["taskText"].get("sha256"),
                 "actual": fxlib.sha256_file(task) if task.is_file() else "absent"})
    oracle = spec.raw["oracle"]
    for name, key in (("oracle", "path"), ("manifest", "manifest")):
        target = Path(oracle[key])
        rows.append({"what": name, "source": str(target),
                     "pinned": oracle.get("fingerprint" if name == "oracle"
                                          else "manifestFingerprint"),
                     "actual": fxlib.tree_digest(target)})
    for row in rows:
        row["ok"] = row["pinned"] == row["actual"]
    return rows

def stale_pins(spec) -> list:
    """Re-hash what the spec pins, with this lane's tree digest.

    `scenario_spec.stale_pins()` uses `h0b_core.tree_fingerprint`, which sorts the file
    list with `Path` ordering -- case-insensitive on Windows and case-sensitive
    elsewhere -- so its digest is not comparable across platforms. This lane records
    `fingerprintAlgorithm` in every spec and checks it with one algorithm everywhere:
    rows `<posix relative path>\0sha256:<hex>`, sorted by that byte string, build
    output excluded.
    """
    rows = []
    fixture = Path(spec.raw["fixture"]["source"])
    rows.append({"what": "fixture", "source": str(fixture),
                 "pinned": spec.raw["fixture"].get("fingerprint"),
                 "actual": fxlib.tree_digest(fixture)})
    task = Path(spec.raw["taskText"]["path"])
    rows.append({"what": "taskText", "source": str(task),
                 "pinned": spec.raw["taskText"].get("sha256"),
                 "actual": fxlib.sha256_file(task) if task.is_file() else "absent"})
    oracle = spec.raw["oracle"]
    rows.append({"what": "oracle", "source": oracle["path"],
                 "pinned": oracle.get("fingerprint"),
                 "actual": fxlib.tree_digest(Path(oracle["path"]))})
    rows.append({"what": "manifest", "source": oracle["manifest"],
                 "pinned": oracle.get("manifestFingerprint"),
                 "actual": fxlib.tree_digest(Path(oracle["manifest"]))})
    for row in rows:
        row["ok"] = row["pinned"] == row["actual"]
    return [row for row in rows if not row["ok"]]


def render(spec, args) -> dict:
    task = spec.task_text()
    verification = spec.verification_spec(workspace=Path("{workspace}"),
                                          report=Path("{report}"),
                                          baseline=Path("{baseline}"))
    cost = spec.cost()
    criteria = resolve_criteria(spec)
    inherited = spec.raw.get("inheritance")
    budgets = spec.raw["budgets"]
    return {
        "mode": "dry-run",
        "spec": {"path": str(spec.path), "scenario": spec.scenario,
                 "sample": spec.sample, "attempt": spec.attempt,
                 "retainedSet": spec.raw["retainedSet"],
                 "pins": pin_table(spec)},
        "fixture": spec.raw["fixture"],
        "taskText": {"path": spec.raw["taskText"]["path"],
                     "sha256": spec.raw["taskText"]["sha256"],
                     "chars": len(task),
                     "firstLine": task.strip().splitlines()[0] if task.strip() else ""},
        "inheritance": inherited,
        "executionSurface": spec.raw["executionSurface"],
        "budgets": {"maxRequests": budgets["maxRequests"], "maxTokens": budgets["maxTokens"],
                    "capRequests": budgets["capRequests"], "capTokens": budgets["capTokens"],
                    "wallClockMs": budgets["wallClockMs"],
                    "timeoutSeconds": budgets["timeoutSeconds"],
                    "expectedModelCallsLow": budgets.get("expectedModelCallsLow"),
                    "expectedModelCallsHigh": budgets.get("expectedModelCallsHigh")},
        "costFromSpec": cost,
        "verificationCommand": verification["command"],
        "verificationExpectExitCode": verification["expectExitCode"],
        "allowedPaths": spec.raw["allowedPaths"],
        "boundaries": {"inputs": len(spec.raw["boundaries"]["inputs"]),
                       "mustStayIdentical": spec.raw["boundaries"]["mustStayIdentical"]},
        "terminalExpectations": {name: value["must"]
                                 for name, value in spec.raw["terminalExpectations"].items()},
        "criteria": criteria,
        "criteriaUnresolved": [row["criterion"] for row in criteria if not row["resolvable"]],
        "plannedArgv": {
            "shape": ["<pet-harness>", "run", "--root", "<store>", "--workspace", "<workspace>",
                      "--provider", "openai", "--model", "<product model>",
                      "--base-url", "<tap>", "--api-key-env", "<product env>",
                      "--task", "<task.json>", "--max-requests", str(budgets["maxRequests"]),
                      "--max-tokens", str(budgets["maxTokens"]),
                      "--max-wall-clock-ms", str(budgets["wallClockMs"]),
                      "--verification", "<verify-spec.json>", "--approval",
                      spec.raw["executionSurface"].get("approval", "allow"),
                      "--allow-interpreters"],
            "resolvedAtRunTime": ["the harness binary", "the provider endpoint and key",
                                  "the model id"],
        },
        "note": ("dry run: no provider resolved, no key read, no request sent, no process "
                 "spawned, nothing written"),
    }


class ScriptError(RuntimeError):
    """A `--fake-turns` path this driver cannot honour. Never a verdict about a turn."""


def _render(value, context: dict):
    """Replace `{workspace}` / `{report}` / ... in a turn's strings, recursively.

    Deliberately not `str.format`: a turn carries JSON arguments and paths, and a stray
    brace must not turn into a `KeyError` or a silently swallowed field (`h0b_core._subst`
    is the same rule for verifier argv). A turn written as `{workspace}/out/answer.txt`
    that is *not* rendered makes the harness create a directory literally named
    `{workspace}` and write the answer somewhere nobody verifies -- the script runs and
    proves nothing.
    """
    if isinstance(value, str):
        for key, replacement in context.items():
            value = value.replace("{" + key + "}", str(replacement))
        return value
    if isinstance(value, list):
        return [_render(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render(item, context) for key, item in value.items()}
    return value


def read_turns(path: str, context: dict) -> list:
    """The turns a scripted endpoint answers with; `[]` means the canned single answer.

    `lanes/real/run_one.py` writes this file from a sample's `scriptedTurns`, so a sample
    declared as two turns has to be *served* as two. Handing the endpoint one canned
    answer plus `repeat_last` turned every scripted sample into a turn that spun to the
    request ceiling, and a sample stating `expectedModelCallsHigh: 2` could never be met.

    The workspace is only known here, so the turns' placeholders are rendered against
    `context` at read time rather than when the spec was written.

    A path that was **given** and cannot be honoured is an error, not a fallback:
    answering with the canned text instead would run a different sample than the one
    named, and the bundle would not say so.
    """
    if not path:
        return []
    turns_path = Path(path)
    if not turns_path.is_file():
        raise ScriptError(f"--fake-turns {path}: no such file")
    try:
        document = json.loads(turns_path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ScriptError(f"--fake-turns {path}: not JSON ({error})")
    turns = document.get("turns") if isinstance(document, dict) else None
    if not isinstance(turns, list) or not turns:
        raise ScriptError(f"--fake-turns {path}: no non-empty `turns` array")
    return [_render(turn, context) for turn in turns]


def execute(spec, args) -> int:
    """One real turn, its external verifier, and the shared run bundle.

    Every fact in the bundle is measured: the pins are recomputed here, the exit code is
    the child's, the request count is the tap's, and the verdict is the verifier's own
    exit code -- which runs only after the harness process is gone.
    """
    runners = H0C / "fx4" / "runners"
    for path in (H0C / "common", runners):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import bundle45 as bundle
    from tap_endpoint import TapEndpoint, TapProxy

    label = args.label
    out_root = Path(args.out or (HERE / "runs" / "scenario"))
    cell = bundle.Cell(out_root, label, spec.scenario, spec.sample, spec.attempt)
    surface = spec.raw["executionSurface"]
    budgets = spec.raw["budgets"]
    horizon = spec.raw["oracle"]["command"]
    placeholder = {"python": sys.executable, "workspace": str(cell.workspace),
                   "baseline": str(cell.baseline), "report": str(cell.report)}

    # -- preflight, before a single request ---------------------------------------
    try:
        turns = read_turns(args.fake_turns, placeholder)
        script_row = bundle.preflight_row(
            "fake-turns", True,
            f"{len(turns)} scripted turn(s) from {args.fake_turns}" if turns
            else "none named: one canned answer, repeated to the request ceiling")
    except ScriptError as error:
        turns, script_row = [], bundle.preflight_row("fake-turns", False, str(error))
    rows = [script_row]
    binary = identity_module.binary_path()
    rows.append(bundle.preflight_row("binary-present", binary.is_file(), str(binary)))
    rows.append(bundle.preflight_row("verifier-present", Path(horizon[1]).is_file(),
                                    horizon[1]))
    rows.append(bundle.preflight_row("fixture-present",
                                    Path(spec.raw["fixture"]["source"]).is_dir(),
                                    spec.raw["fixture"]["source"]))
    free = bundle.disk_free_bytes(out_root if out_root.exists() else out_root.parent)
    rows.append(bundle.preflight_row("disk-space", free < 0 or free >= bundle.SLACK_BYTES,
                                    f"{free} bytes free"))
    stale = bundle.leftover_processes(str(cell.root))
    rows.append(bundle.preflight_row("no-leftover-harness", not stale,
                                     f"{len(stale)} harness process(es) mention this cell"))
    if args.endpoint == "real":
        print("run_scenario: --endpoint real is refused: without a request tap, the "
              "request count is the product's own claim. Use --endpoint proxy "
              "--upstream <real base url>.", file=sys.stderr)
        return 3
    real_mode = args.endpoint == "proxy"
    upstream = args.upstream or os.environ.get("FX1_REAL_BASE_URL", "")
    key_env = args.api_key_env or os.environ.get("FX1_REAL_API_KEY_ENV", "") \
        or bundle_key_env()
    model = args.model or os.environ.get("FX1_REAL_MODEL", "") or "fx1-tap-model"
    if real_mode:
        rows.append(bundle.preflight_row("real-mode:upstream", bool(upstream),
                                        f"FX1_REAL_BASE_URL -> "
                                        f"{'set' if upstream else 'unset'}"))
        rows.append(bundle.preflight_row(
            "real-mode:key-env", bool(os.environ.get(key_env)),
            f"the key lives in {key_env!r}; set={bool(os.environ.get(key_env))} "
            f"(the value is never read into the bundle)"))
    if [row for row in rows if not row["ok"]]:
        bundle.write_preflight(cell, rows)
        for row in rows:
            if not row["ok"]:
                print(f"preflight: {row['check']} failed: {row['detail']}",
                      file=sys.stderr)
        print("run_scenario: refused before any request", file=sys.stderr)
        return 3

    cell.prepare(force=args.force)
    bundle.write_preflight(cell, rows)
    bundle.write_json(cell.root / "env.json",
                      {"envNames": [name for name in (key_env, "FX1_REAL_BASE_URL",
                                                     "FX1_REAL_API_KEY_ENV",
                                                     "FX1_REAL_MODEL") if name],
                       "credentialValueRecorded": False})
    shutil.copy2(spec.path, cell.run_dir / "spec.json")
    task_path = cell.run_dir / "task.json"
    bundle.write_json(task_path, {"text": spec.task_text(),
                                  "sessionId": f"session:fx1-{label}",
                                  "branchId": "branch:main"})
    inherited = spec.raw.get("inheritance")
    if inherited:
        source = Path(args.inherit_from or "")
        if not (source / "workspace").is_dir():
            print("run_scenario: this sample inherits an artifact; pass "
                  "--inherit-from <a previous cell root>", file=sys.stderr)
            return 3
        bundle.copy_tree(source / "workspace", cell.workspace)
        baseline_root = source / "baseline"
        bundle.copy_tree(baseline_root if baseline_root.is_dir()
                         else Path(spec.raw["fixture"]["source"]), cell.baseline)
    else:
        bundle.copy_tree(Path(spec.raw["fixture"]["source"]), cell.workspace)
        bundle.copy_tree(Path(spec.raw["fixture"]["source"]), cell.baseline)
    verify_spec = spec.verification_spec(workspace=cell.workspace,
                                        report=cell.report, baseline=cell.baseline)
    bundle.write_json(cell.run_dir / "verify-spec.json", verify_spec)
    cell.store.mkdir(parents=True, exist_ok=True)

    secrets = bundle.Secrets()
    secrets.from_env(key_env)
    env = dict(os.environ)
    env.setdefault(key_env, "local-tap-placeholder-not-a-credential")
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    tap = (TapProxy(upstream, wire_path=cell.run_dir / "wire.jsonl") if real_mode
           else TapEndpoint(turns or [{"text": args.fake_text, "finishReason": "stop"}],
                            wire_path=cell.run_dir / "wire.jsonl",
                            repeat_last=not turns))
    model_config = getattr(args, "model_config", None)
    model_args = (["--model-config", str(model_config)] if model_config else [
        "--context-window", "131072", "--max-output-tokens", "8192",
        "--capabilities", '{"imageInput": false, "toolCalling": true}',
    ])
    tap.start()
    try:
        argv = [str(binary), "run", "--root", str(cell.store),
                "--workspace", str(cell.workspace),
                "--profile", "profile:fx1-" + "".join(
                    character if character.isalnum() else "-"
                    for character in f"{spec.sample}-{label}")[:56],
                "--provider", "openai", "--model", model,
                "--base-url", tap.base_url, "--api-key-env", key_env,
                *model_args,
                "--task", str(task_path),
                "--max-requests", str(budgets["maxRequests"]),
                "--max-tokens", str(budgets["maxTokens"]),
                "--max-wall-clock-ms", str(budgets["wallClockMs"]),
                "--verification", str(cell.run_dir / "verify-spec.json"),
                "--approval", str(surface.get("approval") or "allow"),
                *[str(flag) for flag in surface.get("flags") or []]]
        process = bundle.Process("harness-run", argv, env=env).start()
        captured = process.wait(timeout=float(args.process_timeout))
        cell.write_process_log(process, captured)
    finally:
        tap.stop()

    tap_facts = tap.facts()
    try:
        summary = json.loads(captured.get("stdout") or "{}")
    except ValueError:
        summary = {"_unparsed": bundle.tail(captured.get("stdout") or "", 2000)}
    cell.write_summary(summary, source="stdout of `pet-harness run`")

    # -- the external verifier, after the harness is gone --------------------------
    verifier_argv = [str(placeholder.get(item.strip("{}"), item))
                     if item.startswith("{") else item for item in horizon]
    verifier_argv[0] = sys.executable
    verifier = bundle.run_capture("verifier", verifier_argv, cwd=cell.root,
                                  timeout=float(args.verifier_timeout))
    report = bundle.read_json(cell.report) if cell.report.is_file() else {}
    verdict = str(report.get("verdict") or ("pass" if verifier["exitCode"] == 0
                                            else "fail"))

    changed = sorted(path for path, digest in
                     {**bundle_hashes(cell.baseline), **bundle_hashes(cell.workspace)}.items()
                     if bundle_hashes(cell.baseline).get(path)
                     != bundle_hashes(cell.workspace).get(path))
    facts = {"independentExitCode": verifier["exitCode"],
             "independentVerdict": verdict,
             "terminalState": summary.get("terminalState"),
             "changedFiles": changed,
             "timedOut": captured.get("timedOut", False),
             "modelCalls": summary.get("modelCalls")}
    expectations = spec.raw["terminalExpectations"]
    cause = _cause(facts, summary)
    matched = []
    for name, block in expectations.items():
        holds = all(_holds(fact, facts) for fact in block.get("must") or [])
        matched.append({"outcome": name, "holds": holds,
                        "applies": name == cause, "means": block.get("means")})
    # The group that applies is the one the *cause* names, not any group whose
    # conjunction happens to hold: a failed turn satisfies the `provider-error` shape
    # without any provider error, and reading that as "the provider failed" would invent
    # a cause the run never had.
    chosen = next((entry for entry in matched if entry["applies"]), None)
    terminal_ok = bool(chosen and chosen["holds"])

    store_facts = cell.finalize_store()
    workspace_facts = cell.finalize_workspace()
    wire_rows = [json.loads(line) for line in
                 (cell.run_dir / "wire.jsonl").read_text(encoding="utf-8").splitlines()
                 if line.strip()] if (cell.run_dir / "wire.jsonl").is_file() else []
    cell.write_wire(wire_rows,
                    [{"n": index + 1, "method": "GET", "path": "/v1/models"}
                     for index in range(tap_facts.get("modelsRequests") or 0)])
    cell.write_chain([{"step": "turn1", "process": "p1", "turnId": summary.get("turnId"),
                       "terminalState": summary.get("terminalState"),
                       "exitCode": process.exit_code, "durationMs": process.duration_ms()}])
    controls = {"endpointMode": args.endpoint, "verifierExitCode": verifier["exitCode"],
                "verifierVerdict": verdict, "changedPaths": changed,
                "terminalExpectations": matched, "modelCalls": summary.get("modelCalls"),
                "tapRequests": tap_facts.get("chatRequests"),
                "scriptMode": tap_facts.get("scriptMode")}
    cell.write_controls(controls)
    cell.write_exit(exit_code=process.exit_code, duration_ms=process.duration_ms(),
                    argv=argv, timedOut=captured.get("timedOut", False),
                    terminalState=summary.get("terminalState"))
    leftover = bundle.leftover_processes(str(cell.root))
    leaks = secrets.scan(cell.root)
    deviations = []
    notes = []
    if real_mode:
        deviations.append("endpoint: a loopback tap forwarded each request to the real "
                          "endpoint named by --upstream.")
    else:
        deviations.append("endpoint: FAKE. A local scripted endpoint answered every "
                          "request; this run proves the plumbing, not a model.")
        if turns:
            notes.append("the answers are the sample's own `scriptedTurns`, replayed; a "
                         "green verdict says the script replays end to end, not that a "
                         "model solved the task.")
        else:
            notes.append("the canned answer never solves the task on purpose: a scripted "
                         "'answer' would be a fabricated green sample.")
    manifest = bundle.write_manifest(cell, {
        "lane": "RUNNER", "scenario": spec.scenario, "sample": spec.sample,
        "attempt": spec.attempt, "label": label,
        "runRoot": str(cell.root), "runDir": str(cell.run_dir),
        "createdAt": bundle.now_iso(),
        "spec": {"path": str(spec.path), "sha256": bundle.sha256_file(spec.path),
                 "copied": str(cell.run_dir / "spec.json"),
                 "byteIdentical": bundle.sha256_file(spec.path)
                 == bundle.sha256_file(cell.run_dir / "spec.json")},
        "inputs": {"fixture": {"path": spec.raw["fixture"]["source"],
                               "pinned": spec.raw["fixture"].get("fingerprint"),
                               "actual": fxlib.tree_digest(Path(
                                   spec.raw["fixture"]["source"]))},
                   "verifier": {"path": horizon[1],
                                "pinned": spec.raw["oracle"].get("fingerprint"),
                                "actual": fxlib.sha256_file(Path(horizon[1]))},
                   "task": {"path": str(task_path),
                            "sha256": bundle.sha256_file(task_path)}},
        "provider": {"declared": surface.get("provider"),
                     "used": "openai@tap-proxy" if real_mode
                     else "openai@tap-endpoint(fake)",
                     "realProviderCalls": (tap_facts.get("chatRequests") or 0)
                     if real_mode else 0,
                     "model": model},
        "processes": [process.facts()],
        "judged": {"exitCode": process.exit_code, "durationMs": process.duration_ms(),
                   "timedOut": captured.get("timedOut", False)},
        "tap": {"path": str(cell.run_dir / "wire.jsonl"), "requests": len(wire_rows),
                "modelsRequests": tap_facts.get("modelsRequests") or 0,
                "source": tap_facts.get("source", "tap-endpoint")},
        "usage": {"summary": {"modelCalls": summary.get("modelCalls"),
                              "tokensMeasured": summary.get("tokensMeasured"),
                              "tokensEstimated": summary.get("tokensEstimated"),
                              "usageComplete": summary.get("usageComplete"),
                              "usageMissingRequests": summary.get("usageMissingRequests")},
                  "cost": "unknown: no price list is applied to this run"},
        "store": store_facts, "workspace": workspace_facts,
        "leftoverProcesses": leftover, "secretsLeaked": bool(leaks),
        "secretHits": leaks,
        "verifier": {"argv": verifier_argv, "exitCode": verifier["exitCode"],
                     "durationMs": verifier["durationMs"], "reportPath": str(cell.report),
                     "verdict": verdict, "failed": report.get("failed"),
                     "checks": len(report.get("checks") or {}),
                     "criteria": [row["criterion"] for row in resolve_criteria(spec)],
                     "criteriaUnresolved": [row["criterion"]
                                            for row in resolve_criteria(spec)
                                            if not row["resolvable"]]},
        "deviations": deviations, "notes": notes})
    notes.append(f"the ending was classified as {cause!r} from the turn's own reason "
                 f"codes and the driver's timeout flag; the other groups are reported "
                 f"with `applies: false` so a shape match is never read as a cause.")
    result = {"sample": spec.sample, "label": label, "runRoot": str(cell.root),
              "cause": cause,
              "judgedExitCode": process.exit_code, "tapRequests": len(wire_rows),
              "verifierExitCode": verifier["exitCode"], "verifierVerdict": verdict,
              "terminalExpectations": matched, "terminalOk": terminal_ok,
              "leftoverProcesses": len(leftover),
              "manifest": str(manifest)}
    print(json.dumps(result, ensure_ascii=False))
    if verifier["exitCode"] == 0 and terminal_ok:
        return 0
    return 1


def _cause(facts: dict, summary: dict) -> str:
    """Which ending the run actually had, from its own record -- not by shape matching."""
    if facts.get("timedOut"):
        return "timeout"
    codes = " ".join(str((row or {}).get("code") if isinstance(row, dict) else row)
                     for row in (summary.get("reasonCodes") or []))
    state = str(facts.get("terminalState") or "")
    if "budget" in codes:
        return "budget-exhausted"
    if "provider" in codes:
        return "provider-error"
    if state in ("completed", "completed_verified"):
        return "normal"
    if state == "budget_exhausted":
        return "budget-exhausted"
    if not facts.get("modelCalls"):
        return "refused"
    return "normal"


def bundle_key_env() -> str:
    return "FX1_TAP_KEY"


def bundle_hashes(root: Path) -> dict:
    """`{relative path: sha256}` for the change boundary (fxlib's own digest)."""
    root = Path(root)
    if not root.is_dir():
        return {}
    return {path.relative_to(root).as_posix(): fxlib.sha256_file(path)
            for path in sorted(root.rglob("*")) if path.is_file()}


def _holds(fact: dict, facts: dict) -> bool:
    """One `terminalExpectations.must` entry, judged against the measured facts."""
    name = str(fact.get("fact") or "")
    actual = facts.get(name)
    op = str(fact.get("op") or "eq")
    wanted = fact.get("value")
    if op == "eq":
        return actual == wanted
    if op == "ne":
        return actual != wanted
    if op == "in":
        return isinstance(wanted, list) and actual in wanted
    if op == "truthy":
        return bool(actual)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="drive one H0-C scenario sample")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--label", help="run label (required with --execute)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--inherit-from", help="phase-1 workspace for an inheriting sample")
    parser.add_argument("--out")
    parser.add_argument("--json-out", help="write the rendered plan here")
    parser.add_argument("--endpoint", default="fake", choices=("fake", "proxy", "real"),
                        help="fake = local scripted endpoint; proxy = loopback tap "
                             "forwarding to --upstream; real = refused (no tap)")
    parser.add_argument("--upstream", default="",
                        help="real base URL for --endpoint proxy")
    parser.add_argument("--api-key-env", default="",
                        help="name of the env var holding the key (never its value)")
    parser.add_argument("--model", default="")
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing cell (only for a deliberate rerun)")
    parser.add_argument("--fake-turns", default="",
                        help="JSON file holding a `turns` array for --endpoint fake, one "
                             "turn per request (lanes/real/run_one.py writes it from a "
                             "sample's `scriptedTurns`); absent = one canned answer, "
                             "repeated to the request ceiling")
    parser.add_argument("--fake-text", default=(
        "我先看一下工作区，然后按任务要求修改。"
        "（基础设施演练：回答由本地脚本给出，不代表任何模型行为。）"),
                        help="the canned answer used when --fake-turns names no script")
    parser.add_argument("--process-timeout", default="1200")
    parser.add_argument("--verifier-timeout", default="900")
    args = parser.parse_args()
    if args.execute == args.dry_run:
        parser.error("pass exactly one of --dry-run / --execute")
    if args.execute and not args.label:
        parser.error("--execute needs --label")

    spec = scenario_spec.load(Path(args.spec))
    stale = stale_pins(spec)
    if stale:
        detail = ", ".join(f"{row['what']}={row['actual']}" for row in stale)
        print(f"run_scenario: {args.spec} drifted from what it pins ({detail}); re-pin it "
              "before running, or the verdict describes a different tree", file=sys.stderr)
        return 2
    if args.execute:
        return execute(spec, args)
    plan = render(spec, args)
    if args.json_out:
        fxlib.write_json(Path(args.json_out), plan)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0 if not plan["criteriaUnresolved"] else 1


if __name__ == "__main__":
    sys.exit(main())
