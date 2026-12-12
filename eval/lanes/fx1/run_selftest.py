"""Run a fixture scenario's counterfactual battery: every variant gets a real verdict.

    python run_selftest.py --scenario t01 [--only wrong-fix]

A verifier that cannot be made to fail is not a verifier. This runner builds each
declared counterfactual from the pristine fixture, runs the *real* verifier process
against it, and compares the real exit code with the verdict the counterfactual is
supposed to earn:

* a counterfactual that was supposed to be rejected and was not is a **defect in the
  verifier** and fails the run;
* the reference fix that was supposed to be accepted and was not is a **defect in the
  fixture or the verifier** and fails the run too.

Nothing here is judged by a model, and nothing here contacts a provider.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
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

import fxlib  # noqa: E402

SCENARIOS = {
    "t01": {
        "builder": HERE / "t01" / "tools" / "counterfactuals.py",
        "verifier": HERE / "t01" / "tools" / "verify_t01.py",
        "manifestDir": HERE / "t01" / "expected",
        "fixtures": HERE / "t01" / "fixtures",
        "verifierName": "verify_t01",
    },
    "t02": {
        "builder": HERE / "t02" / "tools" / "counterfactuals.py",
        "verifier": HERE / "t02" / "tools" / "verify_t02.py",
        "manifestDir": HERE / "t02" / "expected",
        "fixtures": HERE / "t02" / "fixtures",
        "verifierName": "verify_t02",
    },
    "t03": {
        "builder": HERE / "t03" / "tools" / "counterfactuals.py",
        "verifier": HERE / "t03" / "tools" / "verify_t03.py",
        "manifestDir": HERE / "t03" / "expected",
        "fixtures": HERE / "t03" / "fixtures",
        "verifierName": "verify_t03",
    },
}


def load_module(path: Path):
    spec = importlib.util.spec_from_file_location(f"h0c_{path.stem}", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description="run a fixture scenario's counterfactuals")
    parser.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    parser.add_argument("--only", help="substring filter over sample/variant")
    parser.add_argument("--out", help="default: <lane>/runs/<scenario>")
    args = parser.parse_args()

    config = SCENARIOS[args.scenario]
    builder = load_module(config["builder"])
    out_dir = Path(args.out) if args.out else HERE / "runs" / args.scenario
    rows = []
    started = time.time()
    for (sample, variant), declared in builder.EXPECTED.items():
        inherits = None
        if isinstance(declared, dict):
            expected = declared["verdict"]
            manifest_name = declared.get("manifest", "manifest.json")
            inherits = declared.get("inherits")
        else:
            expected = declared
            manifest_name = "manifest.json"
        label = f"{sample}/{variant}"
        if args.only and args.only not in label:
            continue
        cell = out_dir / sample / variant
        if cell.exists():
            import shutil
            shutil.rmtree(cell)
        cell.mkdir(parents=True, exist_ok=True)
        workspace = cell / "workspace"
        # A phase that inherits starts from the *artifact* of the earlier phase, with
        # its own fresh store: byte copy in, no session state of any kind.
        baseline = Path(config["fixtures"]) / sample
        if inherits:
            baseline = cell / "baseline-artifact"
            builder.materialise_phase(sample, inherits, baseline)
        built = builder.build(sample, variant, workspace, base=baseline if inherits else None)
        report = cell / "verify-report.json"
        run = fxlib.run(
            [fxlib.python_exe(), str(config["verifier"]),
             "--manifest", str(config["manifestDir"] / sample / manifest_name),
             "--workspace", str(workspace),
             "--baseline", str(baseline),
             "--report", str(report)],
            cwd=HERE, timeout=1200,
        )
        observed = "pass" if run["exitCode"] == 0 else "fail"
        payload = {}
        if report.is_file():
            payload = fxlib.read_json(report)
        verdict_row = {
            "sample": sample,
            "variant": variant,
            "expected": expected,
            "observed": observed,
            "verifierExitCode": run["exitCode"],
            "verifierTimedOut": run["timedOut"],
            "failedBatteries": payload.get("failedBatteries"),
            "passedBatteries": payload.get("passedBatteries"),
            "steps": built["steps"],
            "report": str(report) if report.is_file() else None,
            "durationMs": run["durationMs"],
            "agrees": observed == expected,
        }
        (cell / "verifier-stdout.txt").write_text(
            (run["stdout"] or "") + "\n--- stderr ---\n" + (run["stderr"] or ""),
            encoding="utf-8")
        rows.append(verdict_row)
        flag = "OK  " if verdict_row["agrees"] else "MISMATCH"
        print(f"[{flag}] {label:38} expected={expected:4} observed={observed:4} "
              f"exit={run['exitCode']!r:5} failed={','.join(payload.get('failedBatteries') or [])}")

    summary = {
        "scenario": args.scenario,
        "cells": len(rows),
        "agreed": sum(1 for row in rows if row["agrees"]),
        "mismatched": [f"{row['sample']}/{row['variant']}" for row in rows if not row["agrees"]],
        "reds": sum(1 for row in rows if row["observed"] == "fail"),
        "greens": sum(1 for row in rows if row["observed"] == "pass"),
        "elapsedSeconds": round(time.time() - started, 1),
        "rows": rows,
    }
    fxlib.write_json(out_dir / "selftest-summary.json", summary)
    print(json.dumps({key: summary[key] for key in
                      ("scenario", "cells", "agreed", "reds", "greens", "mismatched",
                       "elapsedSeconds")}, ensure_ascii=False))
    return 0 if not summary["mismatched"] else 1


if __name__ == "__main__":
    sys.exit(main())
