"""Prove every FX4 verifier can go red, then prove it goes green on a correct bundle.

The order is not cosmetic. A verifier that only ever sees a passing bundle has never
demonstrated that it *can* fail: the green run is equally consistent with a verifier
that returns 0 unconditionally. So each verifier is run against every counterexample
bundle first, and the run only counts when

    * the red bundle exits **1**, and
    * every check id the case file names is in the verifier's own failed list, and
    * the same verifier exits **0** on the correct bundle, and
    * the checks it emitted there are exactly the checks the spec declares.

The last point is what keeps a spec honest: a check the verifier stopped emitting
cannot quietly stop being a criterion. A truncated bundle is run too, because "I could
not read it" must be exit 2 and never a pass.

Everything printed here is a real exit code from a real process.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "h0b"))

import fx_core as core  # noqa: E402

BUNDLES = HERE / "bundles"
FIXTURES = HERE / "fixtures"
SPECS = HERE / "specs"
VERIFIERS = HERE / "verifiers"
EVIDENCE = HERE / "evidence"

VERIFIER_FOR = {
    "T09": "t09_boundary.py",
    "T10": "t10_cancel_resume.py",
    "T11": "t11_crash_reconcile.py",
    "T12": "t12_longsession.py",
}


def scenario_of(sample: str) -> str:
    return sample.split("-")[0]


def run_verifier(sample: str, run_dir: Path) -> dict:
    scenario = scenario_of(sample)
    verifier = VERIFIERS / VERIFIER_FOR[scenario]
    argv = [core.python_exe(), str(verifier), "--run-dir", str(run_dir),
            "--fixture", str(FIXTURES / scenario / sample),
            "--spec", str(SPECS / scenario / f"{sample}.json")]
    result = core.run(argv, cwd=HERE, timeout=420)
    report_path = run_dir / "verifier-report.json"
    report = None
    if report_path.is_file():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except ValueError:
            report = None
    return {
        "sample": sample,
        "verifier": str(verifier.relative_to(HERE)),
        "argv": argv,
        "exitCode": result["exitCode"],
        "timedOut": result["timedOut"],
        "stdout": (result["stdout"] or "")[-2000:],
        "stderr": (result["stderr"] or "")[-2000:],
        "report": report,
        "reportPath": str(report_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scoreboard", default=str(EVIDENCE / "verifier-matrix.json"))
    arguments = parser.parse_args()
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    greens = sorted(path.name for path in (BUNDLES / "green").iterdir() if path.is_dir())
    greens = [name for name in greens if name.startswith("T")]
    cases = []
    problems = []

    # -- 1. red first ------------------------------------------------------------
    red_rows, green_rows = [], {}
    for case_file in sorted((BUNDLES / "red").glob("*/case.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        red_dir = case_file.parent
        row = run_verifier(case["greenOf"], red_dir / "run")
        expected = list(case.get("expectFailed") or [])
        failed = list((row["report"] or {}).get("failed") or [])
        missing = [name for name in expected if name not in failed]
        row.update({
            "red": case["red"],
            "greenOf": case["greenOf"],
            "counterexample": case["counterexample"],
            "expectFailed": expected,
            "failedInReport": failed,
            "expectedButNotFailed": missing,
            "verdict": "red" if row["exitCode"] == 1 and not missing else "broken",
        })
        if row["exitCode"] != 1:
            problems.append(f"{case['red']}: verifier exited {row['exitCode']}, expected 1 "
                            f"(a counterexample must be rejected)")
        if missing:
            problems.append(f"{case['red']}: these checks did NOT fail: {missing}; "
                            f"the verifier is blind to the defect it exists for")
        red_rows.append(row)

    # -- 2. then green -----------------------------------------------------------
    for sample in greens:
        row = run_verifier(sample, BUNDLES / "green" / sample / "run")
        spec = json.loads((SPECS / scenario_of(sample) / f"{sample}.json")
                          .read_text(encoding="utf-8"))
        declared = list(spec["verifier"]["checks"])
        emitted = sorted((row["report"] or {}).get("checks") or {})
        row.update({
            "declaredChecks": declared,
            "emittedChecks": emitted,
            "declaredButNotEmitted": sorted(set(declared) - set(emitted)),
            "emittedButNotDeclared": sorted(set(emitted) - set(declared)),
            "verdict": "green" if row["exitCode"] == 0
                       and sorted(declared) == emitted else "broken",
        })
        if row["exitCode"] != 0:
            problems.append(f"{sample}: verifier exited {row['exitCode']} on the correct "
                            f"bundle; failed={(row['report'] or {}).get('failed')}")
        if sorted(declared) != emitted:
            problems.append(f"{sample}: spec declares checks the verifier does not emit "
                            f"({row['declaredButNotEmitted']}) or the reverse "
                            f"({row['emittedButNotDeclared']})")
        green_rows[sample] = row

    # -- 3. unreadable and wrong input must be exit 2, never 0 -------------------
    # "I could not read it" is not a verdict, and a bundle that is present but broken
    # must not be scored as either pass or fail. Three shapes are tried, because there
    # are three ways to be unreadable: missing, unparsable, and shape-drifted.
    broken = [
        ("missing-summary", {"keep": ["exit.json", "spec.json", "task.json", "store",
                                      "workspace"]}),
        ("unparsable-summary", {"keep": ["exit.json", "spec.json", "task.json", "store",
                                         "workspace"], "garbage": "summary.json"}),
        ("no-store", {"keep": ["summary.json", "exit.json", "spec.json", "task.json",
                               "workspace"]}),
    ]
    source = BUNDLES / "green" / greens[0] / "run"
    for name, recipe in broken:
        case_dir = EVIDENCE / "broken-input" / name
        if case_dir.exists():
            shutil.rmtree(case_dir)
        (case_dir / "run").mkdir(parents=True)
        for item in recipe["keep"]:
            src, dst = source / item, case_dir / "run" / item
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        if recipe.get("garbage"):
            (case_dir / "run" / recipe["garbage"]).write_bytes(b"{not json at all")
        row = run_verifier(greens[0], case_dir / "run")
        verdict = "ok" if row["exitCode"] == 2 else "broken"
        cases.append({
            "case": name,
            "expectExitCode": 2,
            "actualExitCode": row["exitCode"],
            "verdict": verdict,
            "detail": (row["report"] or {}).get("verdict"),
        })
        if row["exitCode"] != 2:
            problems.append(f"{name}: exited {row['exitCode']}; an unreadable bundle must "
                            f"be 2, never 0 (a pass) and never 1 (a verdict about the work)")

    scoreboard = {
        "generatedAt": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
        "realProviderCalls": 0,
        "harnessProcessesStarted": 0,
        "red": red_rows,
        "green": [green_rows[name] for name in sorted(green_rows)],
        "extraCases": cases,
        "problems": problems,
        "totals": {
            "redCases": len(red_rows),
            "redRejected": sum(1 for row in red_rows if row["verdict"] == "red"),
            "greenCases": len(green_rows),
            "greenAccepted": sum(1 for row in green_rows.values()
                                 if row["verdict"] == "green"),
            "unreadableCases": len(cases),
            "problems": len(problems),
        },
    }
    core.write_json(Path(arguments.scoreboard), scoreboard)

    print(f"{'case':46} {'exit':>4}  verdict  detail")
    for row in red_rows:
        detail = "rejected" if row["verdict"] == "red" else \
            f"NOT rejected: missing {row['expectedButNotFailed'][:3]}"
        print(f"{row['red']:46} {row['exitCode']!s:>4}  {row['verdict']:7}  {detail}")
    for name in sorted(green_rows):
        row = green_rows[name]
        detail = "accepted" if row["verdict"] == "green" else "NOT accepted"
        print(f"{name:46} {row['exitCode']!s:>4}  {row['verdict']:7}  {detail} "
              f"({len(row['emittedChecks'])} checks)")
    for case in cases:
        print(f"{case['case']:46} {case['actualExitCode']!s:>4}  {case['verdict']}")
    print(json.dumps(scoreboard["totals"], ensure_ascii=False))
    if problems:
        print("\nproblems:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
