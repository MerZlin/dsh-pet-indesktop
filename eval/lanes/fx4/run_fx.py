"""FX4 entry point: `--dry-run` plans a sample and refuses to execute it.

Why the only implemented mode is a dry run
------------------------------------------
This lane builds fixtures and verifiers; the real runs are batch H0-D's job, executed
once, serially, against the frozen tree. A half-armed runner here would invite a
scattered execution that competes with the full re-verification for CPU and quietly
becomes the evidence. So `--execute` exists only to say no, and `--dry-run` does the
five things that make a spec trustworthy *before* anything runs:

  1. the shape pins still match the Rust source they were extracted from;
  2. the fixture tree still matches the generator that describes it;
  3. the spec files still match the builder (a hand edit is a failure, not a tweak);
  4. every pin inside every spec still hashes to what it names -- fixture, verifier,
     task payload, provider script and binary;
  5. the plan is printed: what would run, on which surface, for how many requests,
     with which endings allowed.

`--verifiers` adds the last thing: the red/green matrix, run for real, because a
verifier that cannot go red is not a verifier.

Exit codes: 0 all checks pass; 1 something drifted or a verifier cannot fail;
3 asked to execute (refused).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "h0b"))

import fx_core as core  # noqa: E402
import h0b_core  # noqa: E402

PY = sys.executable
SPECS = HERE / "specs"
SCENARIOS = ("T09", "T10", "T11", "T12")


def _run_sibling(script: str, *flags) -> dict:
    argv = [PY, str(HERE / script), *flags]
    result = core.run(argv, cwd=HERE, timeout=600)
    return {"argv": argv, "exitCode": result["exitCode"],
            "stdout": (result["stdout"] or "").strip(),
            "stderr": (result["stderr"] or "").strip()}


def check_pins(spec) -> list:
    """Every fingerprint a spec names, recomputed now."""
    raw = spec.raw
    rows = []
    fixture = raw["fixture"]
    actual = core.tree_fingerprint(Path(fixture["source"]))
    rows.append({"what": "fixture", "path": fixture["source"],
                 "pinned": fixture["fingerprint"], "actual": actual,
                 "ok": actual == fixture["fingerprint"]})
    oracle = raw["oracle"]
    actual = core.sha256_file(Path(oracle["source"]))
    rows.append({"what": "verifier", "path": oracle["source"],
                 "pinned": oracle["fingerprint"], "actual": actual,
                 "ok": actual == oracle["fingerprint"]})
    surface = raw["surface"]
    for key, label in (("taskFingerprint", "task"), ("scriptFingerprint", "script")):
        if not surface.get(key):
            continue
        source = surface["task"] if label == "task" else surface["script"]
        actual = core.sha256_file(Path(source))
        rows.append({"what": label, "path": source, "pinned": surface[key],
                     "actual": actual, "ok": actual == surface[key]})
    binary = Path(surface.get("binary") or "")
    if binary.is_file() and surface.get("binaryFingerprint"):
        actual = core.tree_fingerprint(binary)
        rows.append({"what": "binary", "path": str(binary),
                     "pinned": surface["binaryFingerprint"], "actual": actual,
                     "ok": actual == surface["binaryFingerprint"]})
    return rows


def _window_row(surface: dict) -> dict:
    """The context/output pair and the fold threshold it implies (T12 declares them).

    The threshold `contextWindow - maxOutputTokens` is what decides when the loop folds,
    so it belongs in the plan: a pair whose threshold sits above anything the model will
    ever reach cannot produce the two compactions the sample asks for, and that failure
    must be visible before a real run rather than after it.
    """
    window = surface.get("contextWindow")
    output = surface.get("maxOutputTokens")
    if window is None and output is None:
        return {}
    row = {"contextWindow": window, "maxOutputTokens": output}
    if isinstance(window, int) and isinstance(output, int):
        row["foldThreshold"] = window - output
    calibration = surface.get("calibration") or {}
    if calibration:
        row["declaredFoldThreshold"] = calibration.get("foldThreshold")
        row["calibrationMatches"] = (row.get("foldThreshold")
                                     == calibration.get("foldThreshold"))
    return row


def plan_for(spec) -> dict:
    raw = spec.raw
    surface = raw["surface"]
    budgets = raw["budgets"]
    tasks = [surface["task"]] + ([surface["task2"]] if surface.get("task2") else [])
    if surface.get("tasks"):
        tasks = list(surface["tasks"])
    return {
        "scenario": spec.scenario,
        "sample": spec.sample,
        "attempt": spec.attempt,
        "surface": f"{surface.get('kind')}/{surface.get('mode')}",
        "provider": surface.get("provider"),
        "realProvider": bool(surface.get("realProvider")),
        "phases": surface.get("phases"),
        "taskPayloads": tasks,
        "budgets": {"maxRequests": budgets.get("maxRequests"),
                    "maxWallClockMs": budgets.get("maxWallClockMs"),
                    "timeoutSeconds": budgets.get("timeoutSeconds"),
                    # W9: the plan has to show how the request cap is composed, otherwise
                    # "11 <= 10" and "49 <= 48" are only visible after a real run.
                    "requestBudget": budgets.get("requestBudget")},
        "window": _window_row(surface),
        "plannedModelCalls": surface.get("plannedModelCalls"),
        "allowedEndings": raw["allowedEndings"],
        "terminalExpectations": raw["terminalExpectations"],
        "criteria": len(raw["criteria"]),
        "verifierChecks": len(raw["verifier"]["checks"]),
        "immutable": raw["boundaries"]["mustStayIdentical"],
        "writable": raw["allowedPaths"],
        "bundle": raw["bundle"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="FX4 dry run (never executes a sample)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--verifiers", action="store_true",
                        help="also run the red/green verifier matrix")
    parser.add_argument("--only", default="", help="scenario filter, e.g. T11")
    parser.add_argument("--json", default="", help="write the plan to this file")
    arguments = parser.parse_args()

    if arguments.execute:
        print("run_fx: this lane builds fixtures and verifiers only. Real execution is "
              "batch H0-D's job (serial, frozen tree, real provider); nothing here starts "
              "a harness process or calls a provider.", file=sys.stderr)
        return 3
    if not arguments.dry_run:
        print("run_fx: pass --dry-run (the only implemented mode)", file=sys.stderr)
        return 3

    report = {"mode": "dry-run", "startedAt": __import__("time").strftime(
        "%Y-%m-%dT%H:%M:%S"), "checks": {}, "specs": [], "problems": []}

    # 1-3. the three drift checks, each a real process with a real exit code.
    report["checks"]["schema-pins"] = _run_sibling("extract_schema.py", "--check")
    report["checks"]["fixtures"] = _run_sibling("make_fixtures.py", "--check")
    report["checks"]["specs"] = _run_sibling("make_specs.py", "--check")
    for name, row in report["checks"].items():
        if row["exitCode"] != 0:
            report["problems"].append(f"{name}: exit {row['exitCode']}: {row['stdout'][-400:]}")

    # 4-5. every spec: pins recomputed, plan printed.
    paths = sorted(SPECS.rglob("*.json"))
    if arguments.only:
        paths = [path for path in paths if path.parent.name == arguments.only]
    for path in paths:
        try:
            spec = h0b_core.load_spec(path)
        except h0b_core.SpecError as error:
            report["problems"].append(str(error))
            continue
        pins = check_pins(spec)
        stale = [row for row in pins if not row["ok"]]
        entry = {"spec": str(path.relative_to(HERE)), "pins": pins,
                 "plan": plan_for(spec), "stale": [row["what"] for row in stale]}
        report["specs"].append(entry)
        for row in stale:
            report["problems"].append(
                f"{spec.label}: {row['what']} pin is stale ({row['actual']} != "
                f"{row['pinned']})")

    costs = h0b_core.aggregate_cost([h0b_core.load_spec(SPECS / spec.scenario
                                                       / f"{spec.sample}.json")
                                    for spec in
                                    [h0b_core.load_spec(path) for path in paths]])
    report["cost"] = costs

    if arguments.verifiers:
        report["checks"]["verifier-matrix"] = _run_sibling("check_verifiers.py")
        if report["checks"]["verifier-matrix"]["exitCode"] != 0:
            report["problems"].append(
                "verifier-matrix: " + report["checks"]["verifier-matrix"]["stdout"][-800:])

    # -- print the plan -----------------------------------------------------------
    print(f"FX4 dry run  ({len(report['specs'])} spec(s))")
    print("drift checks:")
    for name, row in report["checks"].items():
        print(f"  {name:16} exit={row['exitCode']!s:>3}  {row['stdout'].splitlines()[-1][:90] if row['stdout'] else ''}")
    print()
    for entry in report["specs"]:
        plan = entry["plan"]
        print(f"{plan['scenario']}/{plan['sample']}")
        print(f"  surface      {plan['surface']}  provider={plan['provider']}  "
              f"realProvider={plan['realProvider']}")
        print(f"  phases       {' -> '.join(plan['phases'] or [])}")
        print(f"  task files   {[Path(item).name for item in plan['taskPayloads']]}")
        print(f"  budgets      requests={plan['budgets']['maxRequests']} "
              f"wall={plan['budgets']['maxWallClockMs']}ms "
              f"processTimeout={plan['budgets']['timeoutSeconds']}s "
              f"plannedCalls={plan['plannedModelCalls']}")
        request_budget = plan["budgets"].get("requestBudget") or {}
        if request_budget:
            print(f"  request cap  total={request_budget.get('totalRequests')} = work "
                  f"{request_budget.get('workRequests')} + closeout "
                  f"{request_budget.get('finalizationReserve')}")
            print(f"  cap reason   {request_budget.get('source')}")
        window = plan.get("window") or {}
        if window:
            print(f"  window       context={window.get('contextWindow')} "
                  f"output={window.get('maxOutputTokens')} "
                  f"foldThreshold={window.get('foldThreshold')}"
                  + (f" (declared {window.get('declaredFoldThreshold')}, "
                     f"match={window.get('calibrationMatches')})"
                     if window.get("declaredFoldThreshold") is not None else ""))
        print(f"  criteria     {plan['criteria']} (1 exit + {plan['verifierChecks']} "
              f"named checks)")
        print(f"  immutable    {plan['immutable'] or '(none)'}")
        print(f"  bundle needs {', '.join(plan['bundle']['required'] + plan['bundle']['also'])}")
        print(f"  allowed      {plan['allowedEndings'][0]}")
        print(f"  pins         {len(entry['pins'])} checked, stale={entry['stale'] or 'none'}")
        print()
    print("cost (summed from the specs, not typed):")
    print(f"  cells={costs['cells']} plannedModelCalls={costs['plannedModelCalls']} "
          f"requestCeiling={costs['maxRequests']} wallCeilingMs={costs['maxWallClockMs']}")
    for name, bucket in sorted(costs["byScenario"].items()):
        print(f"  {name}: cells={bucket['cells']} planned={bucket['plannedModelCalls']} "
              f"ceiling={bucket['maxRequests']}")
    print()
    print("real provider calls: 0")
    print("harness processes started: 0")
    if report["problems"]:
        print("\nproblems:")
        for problem in report["problems"]:
            print(f"  - {problem}")
    report["realProviderCalls"] = 0
    report["harnessProcessesStarted"] = 0
    report["verdict"] = "pass" if not report["problems"] else "fail"
    if arguments.json:
        core.write_json(Path(arguments.json), report)
        print(f"plan written to {arguments.json}")
    return 0 if not report["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
