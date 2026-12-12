"""Run one sample from its spec, then grade it with the spec's own verifier.

    python run_sample.py --spec specs/T07/T07-S1-midturn-plate.json --label dry-1 --dry-run
    python run_sample.py --spec specs/T07/T07-S1-midturn-plate.json --label sc-1 --surface fake
    python run_sample.py --spec specs/T08/T08-S1-....json --label real-1 --surface real \
        --i-approve-real-provider-calls

What is decided where
----------------------
* the **spec** decides the sample: fixture, task text, verifier argv, budgets, what each
  ending means (`terminalExpectations`), and the pins.
* this **runner** decides nothing about correctness. It copies the fixture into a fresh
  run root, starts the tap, runs `pet-harness run` as a real child process, records the
  real exit code, the request facts and the workspace hashes, and then runs the verifier
  **as its own process**. The verdict is the verifier's exit code.
* `--surface fake` answers with H0-B's scripted endpoint (`h0b/fake_model.py`), so the
  wire, the store and the tool results are real while the model calls cost nothing.
  `--surface real` is the only path that reaches a provider, and it refuses to start
  without an explicit operator sentence.
* a spec that declares `executionSurface.searchService` gets a **declared local search
  backend**: the fixture's scripted SearXNG on loopback, granted by the declaration itself
  (`lib/search_backend.py`). `--search-endpoint` swaps it for a real engine — same run, same
  verifier, still no key.

Exit codes: 0 sample passed, 1 sample failed, 2 usage error, 3 refused (blocked sample,
stale pins, missing prerequisite -- nothing was run or nothing was graded).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[2]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[2]))

from eval import pool  # noqa: E402

sys.path.insert(0, str(HERE / "lib"))
sys.path.insert(0, str(pool.ARCHIVE_ROOT / "h0b"))

import mutants as mutants_module  # noqa: E402
import scripts  # noqa: E402
import search_backend  # noqa: E402
import spec as spec_module  # noqa: E402
import util  # noqa: E402
import wire_tap  # noqa: E402

RUNS = HERE / "runs"
REFUSED = 3


def prepare_workspace(spec, run_dir: Path) -> Path:
    workspace = run_dir / "workspace"
    if workspace.exists() and any(workspace.iterdir()):
        raise SystemExit(f"run_sample: {workspace} already holds a run; pick a new --label")
    util.copy_tree(spec.fixture_workspace(), workspace)
    return workspace


def task_payload(spec, workspace: Path, attach_image: str | None) -> dict:
    payload = {"text": spec.task_text(),
               "sessionId": f"session:h0c-{spec.label}",
               "branchId": "branch:main"}
    if attach_image:
        target = workspace / attach_image
        if not target.is_file():
            raise SystemExit(f"run_sample: --attach-image {attach_image} is not in the workspace")
        payload["attachments"] = [{"kind": "image", "path": attach_image,
                                   "bytes": target.stat().st_size,
                                   "sha256": "sha256:" + util.sha256_file(target)}]
    return payload


def provider_argv(spec, base_url: str) -> list:
    """Who answers the model calls. A real run uses the product's own wiring, verbatim."""
    surface = spec.raw["executionSurface"]
    return ["--provider", surface.get("provider", "openai"),
            "--model", surface.get("model") or "h0c-fake-model",
            "--base-url", base_url,
            "--api-key-env", surface.get("apiKeyEnv") or "H0C_FAKE_KEY"]


def harness_argv(spec, run_dir: Path, workspace: Path, provider: list, task_path: Path,
                 capabilities: dict | None) -> list:
    surface = spec.raw["executionSurface"]
    argv = [str(spec.binary()), "run",
            "--root", str(run_dir / "store"),
            "--workspace", str(workspace),
            *provider,
            "--task", str(task_path),
            "--approval", surface.get("approval", "allow"),
            "--max-requests", str(spec.budget("maxRequests", 18)),
            "--max-tokens", str(spec.budget("maxTokens", 8192)),
            "--max-wall-clock-ms", str(spec.budget("wallClockMs", 240000)),
            "--allow-interpreters"]
    if capabilities is not None:
        argv += ["--capabilities", json.dumps(capabilities)]
    verification = spec.raw["executionSurface"].get("verification")
    if verification:
        argv += ["--verification", str(verification)]
    return argv


def tap_facts(rows: list) -> dict:
    return {
        "requestCount": len(rows),
        "blocked": sum(1 for row in rows if row.get("blocked")),
        "imageRequests": [row["n"] for row in rows if row.get("imageParts")],
        "usageMissing": [row["n"] for row in rows
                         if "chat/completions" in str(row.get("path")) and not row.get("usage")],
        "usage": [{"n": row["n"], "usage": row.get("usage") or {}} for row in rows
                  if "chat/completions" in str(row.get("path"))],
        "statuses": [{"n": row["n"], "status": row.get("status")} for row in rows],
    }


def search_setup(spec, run_dir: Path, endpoint: str | None) -> dict | None:
    """The search backend this sample declares, and who provides it.

    Three facts, one owner each:
    * **which queries** the sample asks — the fixture's `search/backend.json`, read here and
      handed to the scripted turns, so the server's rules and the emulated model cannot drift;
    * **which endpoint** is declared — the spec's `searchService.declaration`, with `{port}`
      filled by the server this call starts (a spec cannot know a free port at pin time);
    * **which engine answers** — the fixture's scripted server by default, or a real endpoint
      on `--search-endpoint` (the minimal real gate: same run, same verifier, no key).

    The declaration is the *only* thing the harness is told; it is what grants the endpoint
    (`pet-harness::policy_with_declared_endpoints`), so nothing here loosens a network rule.
    """
    surface = (spec.raw.get("executionSurface") or {}).get("searchService")
    if not surface:
        if endpoint:
            raise SystemExit("run_sample: --search-endpoint needs a spec that declares a "
                             "searchService; this one has none")
        return None
    script = util.read_json(Path(surface.get("script") or ""))
    if not isinstance(script, dict):
        raise SystemExit(f"run_sample: {surface.get('script')} is missing or is not a JSON "
                         "object; the search script is the fixture's own file")
    declaration = json.loads(json.dumps(surface.get("declaration") or {}))
    declared_endpoint = str((declaration.get("webSearch") or {}).get("endpoint") or "")
    if not declared_endpoint:
        raise SystemExit("run_sample: searchService.declaration names no webSearch.endpoint")
    service = None
    if endpoint:
        declaration["webSearch"]["endpoint"] = endpoint
    else:
        service = search_backend.ScriptedSearchBackend(
            script, log_path=run_dir / "search-requests.jsonl")
        service.start()
        declaration["webSearch"]["endpoint"] = declared_endpoint.replace(
            "{port}", str(service.port))
    declared_endpoint = declaration["webSearch"]["endpoint"]
    return {"declaration": declaration, "service": service, "script": script,
            "endpoint": declared_endpoint, "scripted": service is not None}


def harness_process_count() -> int:
    """How many `pet-harness.exe` processes exist right now, machine-wide."""
    if os.name != "nt":
        return -1
    listing = util.run(["tasklist", "/FI", "IMAGENAME eq pet-harness.exe"], timeout=30)
    text = (listing.get("stdout") or "").lower()
    return text.count("pet-harness.exe")


def leftover_processes(before: int) -> dict:
    """A delta, not an absolute: another lane may legitimately be running a harness.

    The first version of this check reported "a harness is alive" from a machine-wide
    name match, which cannot say whether *this* run left it behind — it flagged a
    concurrent lane's process during the matrix and would have been read as this sample's
    leak. The delta is what this run can actually be blamed for.
    """
    after = harness_process_count()
    return {"checked": os.name == "nt", "before": before, "after": after,
            "delta": None if before < 0 or after < 0 else after - before,
            "alive": None if before < 0 else after - before > 0,
            "note": "machine-wide count of pet-harness.exe before and after this turn"}


def main() -> int:
    parser = argparse.ArgumentParser(description="run one H0-C sample from its spec")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--runs-root", default=None,
                        help="where run directories go (default: this lane's runs/). "
                             "A caller that plants a run directory elsewhere -- the "
                             "selftest's provenance checks do -- needs the refusal to "
                             "happen against *that* root, not against the lane's own")
    parser.add_argument("--surface", choices=("fake", "real"), default="fake")
    parser.add_argument("--dry-run", action="store_true", help="prepare and print the plan, run nothing")
    parser.add_argument("--attach-image", help="attach this workspace-relative image at turn start")
    parser.add_argument("--i-approve-real-provider-calls", action="store_true",
                        help="the operator's sentence: this is the only switch that spends money")
    parser.add_argument("--max-requests", type=int, help="override the spec's ceiling (never raises it)")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--no-verify", action="store_true", help="run the turn, skip the verifier")
    parser.add_argument("--search-endpoint",
                        help="declare this search endpoint instead of the fixture's scripted "
                             "one (the same run with a real engine; needs a spec that declares "
                             "a searchService, and no key)")
    parser.add_argument("--mutant", help="run this counter-example instead of the correct script "
                                        "(see lib/mutants.py); the fixture is unchanged")
    args = parser.parse_args()

    spec = spec_module.load(Path(args.spec))
    if spec.blocked:
        print(f"run_sample: BLOCKED -- {spec.blocked}", file=sys.stderr)
        return REFUSED
    stale = spec.stale_pins()
    if stale:
        detail = "; ".join(f"{row['what']} pinned {row['pinned']} but is {row['actual']}"
                           for row in stale)
        print(f"run_sample: BLOCKED -- {spec.path.name} has drifted ({detail}). Re-pin it "
              "rather than grading a moved oracle.", file=sys.stderr)
        return REFUSED
    if args.surface == "real" and not args.i_approve_real_provider_calls:
        print("run_sample: refused -- --surface real spends a provider call per request; "
              "pass --i-approve-real-provider-calls when that is intended.", file=sys.stderr)
        return REFUSED

    run_dir = (Path(args.runs_root) if args.runs_root else RUNS) / args.label
    workspace = run_dir / "workspace"
    if args.mutant and args.mutant not in mutants_module.MUTANTS:
        print(f"run_sample: unknown mutant {args.mutant!r}", file=sys.stderr)
        return 2
    if args.dry_run:
        # A dry run answers "what would be done", so it prepares nothing and leaves no
        # half-built run root behind.
        task = {"text": spec.task_text(), "sessionId": f"session:h0c-{spec.label}",
                "branchId": "branch:main"}
        if args.attach_image:
            target = spec.fixture_workspace() / args.attach_image
            if not target.is_file():
                raise SystemExit(f"run_sample: --attach-image {args.attach_image} is not in "
                                 "the fixture's workspace")
            task["attachments"] = [{"kind": "image", "path": args.attach_image,
                                    "bytes": target.stat().st_size,
                                    "sha256": "sha256:" + util.sha256_file(target)}]
        task_path = run_dir / "task.json"
    else:
        run_dir.mkdir(parents=True, exist_ok=True)
        workspace = prepare_workspace(spec, run_dir)
        seeds = (mutants_module.PRE_SEED or {}).get(args.mutant or "", {})
        for target, source in seeds.items():
            destination = workspace / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            util.copy_tree(spec.fixture_job() / source, destination) if False else None
            destination.write_bytes((spec.fixture_job() / source).read_bytes())
        attach = args.attach_image or (mutants_module.ATTACH or {}).get(args.mutant or "")
        task = task_payload(spec, workspace, attach)
        task_path = util.write_json(run_dir / "task.json", task)
    report_path = run_dir / "verify.json"
    verifier_argv = spec.verifier_command(workspace=workspace, wire=run_dir / "wire.jsonl",
                                          store=run_dir / "store", report=report_path)
    before = util.tree_hashes(workspace)
    capabilities = spec.raw["executionSurface"].get("capabilities")

    plan = {
        "label": args.label, "sample": spec.sample, "scenario": spec.scenario,
        "attempt": spec.attempt, "capability": spec.capability, "surface": args.surface,
        "runDir": str(run_dir), "workspace": str(workspace), "task": str(task_path),
        "taskChars": len(task["text"]), "attachments": task.get("attachments", []),
        "capabilities": capabilities,
        "searchService": (spec.raw["executionSurface"].get("searchService") or None),
        "searchEndpoint": args.search_endpoint,
        "budgets": spec.cost(),
        "expectation": spec.expectation("normal"),
        "pins": spec.pins(),
        "verifier": verifier_argv,
        "harness": str(spec.binary()),
        "argTemplate": ["<pet-harness>", "run", "--root", "<run>/store", "--workspace",
                        "<ws>", "--provider", "openai", "--model",
                        spec.raw["executionSurface"].get("model") or "<model>",
                        "--base-url", "<tap>", "--api-key-env", "<env>", "--task",
                        "<task.json>", "--approval", spec.raw["executionSurface"].get(
                            "approval", "allow"), "--max-requests",
                        str(spec.budget("maxRequests")), "--max-tokens",
                        str(spec.budget("maxTokens")), "--max-wall-clock-ms",
                        str(spec.budget("wallClockMs"))],
        "note": ("dry run: no provider resolved, no key read, no request sent"
                 if args.dry_run else ""),
    }
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        return 0

    fake_endpoint = None
    tap = None
    search = None
    real_provider: list = []
    try:
        if args.surface == "fake":
            from fake_model import ScriptedEndpoint  # noqa: PLC0415 - H0-B's endpoint
            oracle = util.read_json(spec.fixture_job() / "secret" / "oracle.json") or {}
            search = search_setup(spec, run_dir, args.search_endpoint)
            search_script = (search or {}).get("script")
            if args.mutant:
                if spec.scenario == "T07":
                    turns = mutants_module.t07_turns(args.mutant, workspace, oracle)
                else:
                    turns = mutants_module.t08_turns(args.mutant, oracle, search_script)
            elif spec.scenario == "T07":
                turns = scripts.t07_turns(workspace, oracle)
            else:
                turns = scripts.t08_turns(oracle, search_script)
            fake_endpoint = ScriptedEndpoint(turns, record_path=run_dir / "fake-requests.jsonl")
            upstream = fake_endpoint.start()
        else:
            sys.path.insert(0, str(pool.ARCHIVE_ROOT / "d1-real" / "tools"))
            import d1_lib  # noqa: PLC0415 - only needed for a real run
            config = d1_lib.isolated_config(run_dir / "cfg")
            argv, env_from_product, _key, _name = d1_lib.provider_args(config)
            if not argv:
                print("run_sample: BLOCKED -- the product has no usable provider configured",
                      file=sys.stderr)
                return REFUSED
            upstream = argv[argv.index("--base-url") + 1] if "--base-url" in argv else ""
            if not upstream:
                print("run_sample: BLOCKED -- the product's provider argv has no --base-url",
                      file=sys.stderr)
                return REFUSED
            os.environ.update(env_from_product)
            real_provider = list(argv)
            search = search_setup(spec, run_dir, args.search_endpoint)

        tap = wire_tap.WireTap(upstream, run_dir / "wire.jsonl",
                               cap_requests=int(spec.budget("capRequests", 40)))
        base_url = tap.start()
        if args.surface == "real":
            provider = list(real_provider)
            if "--base-url" in provider:
                provider[provider.index("--base-url") + 1] = base_url
            else:
                provider += ["--base-url", base_url]
        else:
            provider = provider_argv(spec, base_url)
        argv = harness_argv(spec, run_dir, workspace, provider, task_path, capabilities)
        timeout = args.timeout or spec.cost()["timeoutSeconds"] or 240.0
        child_env = {"H0C_FAKE_KEY": "not-a-real-key"}
        if search is not None:
            # The one channel the host's backends arrive through. Whatever this says is what
            # the tool table offers, and what `policy_with_declared_endpoints` grants.
            child_env["PET_HARNESS_HOST_TOOLS"] = json.dumps(search["declaration"],
                                                            ensure_ascii=False)
        before_processes = harness_process_count()
        started = time.time()
        result = util.run(argv, cwd=workspace, timeout=timeout, env=child_env)
        elapsed = round(time.time() - started, 3)
    finally:
        if tap is not None:
            tap.stop()
        if fake_endpoint is not None:
            fake_endpoint.stop()
        if search is not None and search["service"] is not None:
            search["service"].stop()

    rows = util.read_jsonl(run_dir / "wire.jsonl")
    after = util.tree_hashes(workspace)
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    summary = None
    try:
        summary = json.loads(result["stdout"])
    except (TypeError, ValueError, KeyError):
        summary = None

    grade = {"ran": False}
    if args.no_verify:
        grade = {"ran": False, "reason": "--no-verify"}
    else:
        grade_result = util.run(verifier_argv, cwd=HERE, timeout=600)
        report = util.read_json(report_path) or {}
        grade = {"ran": True, "command": verifier_argv,
                 "exitCode": grade_result["exitCode"],
                 "verdict": report.get("verdict"),
                 "failedBatteries": report.get("failedBatteries"),
                 "passed": report.get("passedBatteries"),
                 "failed": report.get("failedBatteryCount"),
                 "stdoutTail": (grade_result["stdout"] or "")[-2500:],
                 "stderrTail": (grade_result["stderr"] or "")[-1500:]}

    observed = {
        "harnessExit": result["exitCode"],
        "terminalState": (summary or {}).get("terminalState"),
        "verifierExit": grade.get("exitCode"),
        "verifierVerdict": grade.get("verdict"),
        "changedFiles": changed,
        "requestCount": len(rows),
    }
    expectation_met, expectation_checks = spec.judge("normal", observed)
    cell = {
        "label": args.label, "scenario": spec.scenario, "sample": spec.sample,
        "attempt": spec.attempt, "capability": spec.capability, "spec": str(spec.path),
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"), "elapsedSeconds": elapsed,
        "surface": args.surface, "argv": argv, "pins": spec.pins(),
        "budgets": spec.cost(), "returnCode": result["exitCode"],
        "timedOut": result.get("timedOut"), "spawnError": result.get("spawnError"),
        "tap": tap_facts(rows), "tapBlockedAfter": getattr(tap, "blocked_after", None),
        "search": (None if search is None else {
            "mode": "scripted" if search["scripted"] else "declared-endpoint",
            "endpoint": search["endpoint"],
            "declaration": search["declaration"],
            "requests": list(search["service"].rows) if search["service"] else [],
            "log": str(run_dir / "search-requests.jsonl") if search["scripted"] else None,
        }),
        "harnessSummary": summary,
        "stdoutTail": (result["stdout"] or "")[-4000:],
        "stderrTail": (result["stderr"] or "")[-4000:],
        "workspaceBefore": before, "workspaceAfter": after, "changedFiles": changed,
        "leftoverProcesses": leftover_processes(before_processes),
        "verifier": grade,
        "expectationChecks": expectation_checks, "expectationMet": bool(expectation_met),
        "mutant": args.mutant, "preSeed": list(((mutants_module.PRE_SEED or {}).get(
            args.mutant or "", {})).items()), "blocked": None,
    }
    util.write_json(run_dir / "cell.json", cell)
    print(json.dumps({key: cell[key] for key in
                      ("label", "sample", "capability", "returnCode", "elapsedSeconds",
                       "tap", "changedFiles", "verifier")},
                     ensure_ascii=False, indent=1)[:4000])
    if grade.get("ran") and grade.get("exitCode") == 0:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
