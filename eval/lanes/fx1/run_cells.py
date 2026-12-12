"""Execute the lane's gate specs: one spec in, one judged cell out, zero provider calls.

This is the lane-local executor for the `h0b-1` spec format. It loads specs through
`h0b_core.load_spec` (so the same required keys and version apply), checks the pins the
spec carries, runs the spec's own prepare step, and then judges the spec's criteria with
`h0b_core.evaluate_criteria`. Nothing here decides a verdict of its own: a cell passes
when every criterion in the spec passes.

A pin that no longer matches is `stale` -- a failure with its own reason. That is how a
counterfactual cell refuses to grade a fixture that has moved since the spec was written.

    python run_cells.py                          # every generated gate spec
    python run_cells.py --only t01a              # one sample
    python run_cells.py --scoreboard out.json
"""
from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _h0c_root() -> Path:
    """`h0c` itself, found by walking up: every lane sits one level below it, and the shared
    library and H0-B's core sit beside it. Written as a search so a lane directory can be moved
    without silently resolving `common` to nothing."""
    for base in (HERE, *HERE.parents):
        if (base / "common" / "fxlib.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))
sys.path.insert(0, str(H0C / "h0b"))

import fxlib  # noqa: E402
import h0b_core as core  # noqa: E402


def _identity_module():
    """`eval.harness_identity` -- the one answer to "which harness binary is this?".

    The scoreboard is where a later reader asks that question about this lane, and the
    answer has to be the same object fx3's scoreboard records; a lane-local path literal
    or digest would make two lanes' numbers look comparable and not be. The search is the
    same walk-up used for the h0c root above.
    """
    for base in (HERE, *HERE.parents):
        if (base / "harness_identity.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module("eval.harness_identity")
    raise SystemExit(f"{__file__}: cannot find eval/harness_identity.py above {HERE}")


harness_identity = _identity_module()


def check_pins(spec) -> tuple:
    """Compare every fingerprint the spec carries with the thing it names."""
    pins = []
    raw = spec.raw
    fixture = raw["fixture"]
    pins.append(_pin("fixture", fixture["source"], fixture["fingerprint"], fixture.get("kind", "dir")))
    oracle = raw["oracle"]
    pins.append(_pin("oracle", oracle["source"], oracle["fingerprint"], oracle.get("kind", "dir")))
    for extra in oracle.get("sources") or []:
        pins.append(_pin(f"oracle:{Path(extra['path']).name}", extra["path"],
                         extra["fingerprint"], "dir"))
    stale = [pin for pin in pins if not pin["ok"]]
    return pins, stale


def _pin(what: str, source: str, pinned: str, kind: str) -> dict:
    path = Path(source)
    actual = fxlib.tree_digest(path) if kind in ("dir", "file") else "unknown-kind"
    return {"what": what, "source": str(path), "pinned": pinned, "actual": actual,
            "ok": actual == pinned}


def prepare(spec, cell_dir: Path) -> list:
    log = []
    plan = spec.raw.get("prepare") or {}
    for step in plan.get("run") or []:
        argv = [str(part).replace("{cell}", str(cell_dir)).replace("{python}", core.python_exe())
                for part in step["argv"]]
        result = core.run(argv, cwd=Path(step.get("cwd") or HERE),
                          timeout=float(step.get("timeoutSeconds", 600)))
        log.append(f"run {' '.join(argv)} -> exit {result['exitCode']!r}")
        if step.get("expectExitCode") is not None and result["exitCode"] != step["expectExitCode"]:
            raise core.SpecError(
                f"prepare step exited {result['exitCode']!r}, expected "
                f"{step['expectExitCode']!r}: {(result['stderr'] or '')[-600:]}")
    return log


def run_cell(spec, out_dir: Path) -> dict:
    cell_dir = out_dir / spec.scenario / spec.sample
    if cell_dir.exists():
        shutil.rmtree(cell_dir)
    cell_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    record = {"scenario": spec.scenario, "sample": spec.sample, "attempt": spec.attempt,
              "specPath": str(spec.path), "retainedSet": spec.raw["retainedSet"],
              "cost": spec.cost(), "cellDir": str(cell_dir),
              "expectedVerdict": spec.raw.get("expectedVerdict"),
              "terminalExpectations": spec.raw["terminalExpectations"],
              "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}
    pins, stale = check_pins(spec)
    record["pins"] = pins
    if stale:
        record.update({"status": "stale",
                       "reason": "a pinned fingerprint no longer matches: "
                                 + ", ".join(f"{pin['what']}={pin['actual']}" for pin in stale),
                       "criteria": [], "elapsedSeconds": round(time.time() - started, 2)})
        core.write_json(cell_dir / "cell.json", record)
        return record
    try:
        record["prepare"] = prepare(spec, cell_dir)
    except core.SpecError as error:
        record.update({"status": "fail", "reason": f"prepare failed: {error}", "criteria": [],
                       "elapsedSeconds": round(time.time() - started, 2)})
        core.write_json(cell_dir / "cell.json", record)
        return record
    context = {"cellDir": str(cell_dir), "spec": spec,
               "format": {"cell": str(cell_dir), "workspace": str(cell_dir / "workspace"),
                          "baseline": str(cell_dir / "baseline"),
                          "python": core.python_exe()},
               "run": {"exitCode": 0, "stdout": "", "stderr": "", "durationMs": 0.0,
                       "argv": []}}
    criteria = core.evaluate_criteria(spec, context)
    failed = [item for item in criteria if item["status"] != "pass"]
    record.update({"status": "pass" if not failed else "fail", "criteria": criteria,
                   "failedCriteria": [item["id"] for item in failed],
                   "commands": {key: {"argv": value["argv"], "exitCode": value["exitCode"],
                                      "durationMs": value["durationMs"]}
                                for key, value in (context.get("commands") or {}).items()},
                   "elapsedSeconds": round(time.time() - started, 2)})
    core.write_json(cell_dir / "cell.json", record)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="run the H0-C gate specs")
    parser.add_argument("specs", nargs="*", help="default: <lane>/specs/**/*.json")
    parser.add_argument("--out", default=str(HERE / "cells"))
    parser.add_argument("--only", help="substring filter over scenario/sample")
    parser.add_argument("--scoreboard", default=str(HERE / "scoreboard.json"))
    parser.add_argument("--fail-fast", action="store_true")
    args = parser.parse_args()

    paths = [Path(item) for item in args.specs] or sorted((HERE / "specs").rglob("*.json"))
    specs = core.load_specs(paths)
    if args.only:
        specs = [spec for spec in specs if args.only in spec.label]
    out_dir = Path(args.out)
    results = []
    for spec in specs:
        record = run_cell(spec, out_dir)
        results.append(record)
        print(f"[{record['status'].upper():5}] {spec.label:44} "
              f"expected={record.get('expectedVerdict')!r:6} "
              f"failed={','.join(record.get('failedCriteria') or [])}")
        if record.get("reason"):
            print(f"        reason: {record['reason']}")
        for item in record.get("criteria") or []:
            if item["status"] != "pass":
                print(f"        {item['id']}: {item['detail']}")
        if args.fail_fast and record["status"] != "pass":
            break
    identity = harness_identity.identity()
    scoreboard = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "specFormat": core.SPEC_VERSION,
        "executor": str(Path(__file__).resolve()),
        # Which build the cells stood on. `identity()` spells the presence flag `present`;
        # the scoreboard spells it `harnessPresent` so the key names its own subject.
        "harnessBinary": identity["harnessBinary"],
        "harnessSha256": identity["harnessSha256"],
        "harnessPresent": identity["present"],
        "cells": [{"scenario": item["scenario"], "sample": item["sample"],
                   "status": item["status"], "expectedVerdict": item.get("expectedVerdict"),
                   "failedCriteria": item.get("failedCriteria") or [],
                   "criteria": item.get("criteria") or [],
                   "commands": item.get("commands") or {},
                   "pins": item.get("pins"), "cellDir": item["cellDir"],
                   "elapsedSeconds": item.get("elapsedSeconds"),
                   "reason": item.get("reason")} for item in results],
        "totals": {
            "cells": len(results),
            "pass": sum(1 for item in results if item["status"] == "pass"),
            "fail": sum(1 for item in results if item["status"] == "fail"),
            "stale": sum(1 for item in results if item["status"] == "stale"),
            "expectedRedCells": sum(1 for item in results if item.get("expectedVerdict") == "fail"),
            "expectedGreenCells": sum(1 for item in results if item.get("expectedVerdict") == "pass"),
            "realProviderCalls": 0,
        },
    }
    core.write_json(Path(args.scoreboard), scoreboard)
    print(json.dumps(scoreboard["totals"], ensure_ascii=False))
    print(f"scoreboard: {args.scoreboard}")
    return 0 if scoreboard["totals"]["fail"] == 0 and scoreboard["totals"]["stale"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
