"""H0-C lane FX2 driver: load the nine specs (--dry-run) and prove each verifier can fail.

Two things this script is allowed to do, and one it is not:

    --dry-run   load every spec, re-read its pins from disk, render the verifier command,
                compile the verifier source, run the spec's local preflight commands.
                Nothing is executed against a workspace and no provider is contacted.
    --selfcheck run each verifier against the green artifact (must exit 0) and against
                every red counterexample (must exit 1 with the check ids the case names).
                Real process exit codes, real wall clock, recorded per case.
    (not)       call a real provider. `realProviderCalls` is 0 and stays 0 in this lane.

    python dryrun.py --dry-run
    python dryrun.py --selfcheck [--only t05] [--fast]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _h0c_root() -> Path:
    """`h0c` itself, found by walking up: the lane sits one level below it and the shared library
    one level below that."""
    for base in (HERE, *HERE.parents):
        if (base / "common" / "h0c_spec.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))

import h0c_spec  # noqa: E402

EVIDENCE = HERE / "evidence" / "fx2"
ARTIFACTS = {
    "T04": HERE / "t04" / "artifacts",
    "T05": HERE / "t05" / "artifacts",
    "T06": HERE / "t06" / "artifacts",
}


def spec_paths() -> list:
    paths = []
    for scenario in ("t04", "t05", "t06"):
        paths.extend(sorted((HERE / scenario / "specs").glob("*.json")))
    return paths


def render(spec: h0c_spec.ScenarioSpec, workspace: str) -> list:
    return spec.verification_command(workspace=workspace)


def preflight(spec: h0c_spec.ScenarioSpec, timeout: int = 30) -> list:
    """Local checks only, and never one that starts a GUI application.

    A word processor is probed by looking at the executable: launching it would take the
    user's real profile lock, which this lane must not touch.
    """
    rows = []
    for entry in spec.raw["executionSurface"].get("preflight", []):
        command = [str(part).replace("{python}", spec.raw["oracle"].get("python") or sys.executable)
                   for part in entry["command"]]
        if entry.get("probe") == "file":
            target = Path(command[0])
            rows.append({"id": entry["id"], "command": command,
                         "exitCode": 0 if target.is_file() else None,
                         "ok": target.is_file(),
                         "tail": [f"{target} {'exists' if target.is_file() else 'is missing'}"],
                         "meaning": entry.get("meaning", "")})
            continue
        try:
            outcome = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                     encoding="utf-8", errors="replace")
            rows.append({"id": entry["id"], "command": command,
                         "exitCode": outcome.returncode,
                         "ok": outcome.returncode == 0,
                         "tail": (outcome.stdout or outcome.stderr or "").strip().splitlines()[-1:]
                         if (outcome.stdout or outcome.stderr) else []})
        except FileNotFoundError:
            rows.append({"id": entry["id"], "command": command, "exitCode": None,
                         "ok": False, "tail": ["the command is not installed"]})
    return rows


def dry_run(only: str | None) -> int:
    report = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "mode": "dry-run",
        "realProviderCalls": 0,
        "specs": [],
    }
    failures = 0
    for path in spec_paths():
        if only and only not in path.parts:
            continue
        row = {"spec": str(path), "loaded": False, "problems": []}
        try:
            spec = h0c_spec.load(path)
            row["loaded"] = True
            row["label"] = spec.label
            row["scenario"] = spec.scenario
            row["sample"] = spec.sample
        except h0c_spec.SpecError as error:
            row["problems"].append(str(error))
            report["specs"].append(row)
            failures += 1
            continue
        row["fixture"] = str(spec.fixture())
        row["taskText"] = spec.raw["taskText"]["path"]
        row["oracle"] = str(spec.verifier())
        pins = spec.pins()
        row["pins"] = pins
        for pin in pins:
            if not pin["ok"]:
                row["problems"].append(
                    f"{pin['what']} pin failed: pinned {pin['pinned']} actual {pin['actual']}"
                    + (f" ({pin['why']})" if pin.get("why") else ""))
        if not spec.fixture().is_dir():
            row["problems"].append(f"fixture {spec.fixture()} is not a directory")
        if not spec.verifier().is_file():
            row["problems"].append(f"verifier {spec.verifier()} is missing")
        else:
            source = spec.verifier().read_text(encoding="utf-8")
            try:
                compile(source, str(spec.verifier()), "exec")
                row["verifierCompiles"] = True
            except SyntaxError as error:
                row["verifierCompiles"] = False
                row["problems"].append(f"verifier does not compile: line {error.lineno} {error.msg}")
        command = render(spec, "<workspace>")
        row["command"] = command
        row["criteriaCount"] = len(spec.raw["criteria"])
        row["counterexamples"] = [case["id"] for case in spec.raw["counterexamples"]]
        row["budget"] = spec.cost()
        green_facts = {"verifierExitCode": 0, "failedChecks": [], "countedInDenominator": True,
                       "reasonCodeNamed": "provider_error"}
        judgments = {}
        for name in spec.raw["terminalExpectations"]:
            ok, detail = spec.judge(name, green_facts)
            judgments[name] = {"ok": ok, "checks": detail}
            if name == "normal" and not ok:
                row["problems"].append("terminalExpectations.normal does not accept a green run")
        row["terminalExpectationsJudged"] = {name: value["ok"] for name, value in judgments.items()}
        row["preflight"] = preflight(spec)
        for entry in row["preflight"]:
            if not entry["ok"]:
                row["problems"].append(f"preflight {entry['id']} failed: {entry['tail']}")
        row["ok"] = not row["problems"]
        if not row["ok"]:
            failures += 1
        report["specs"].append(row)

    report["totals"] = {
        "specs": len(report["specs"]),
        "loaded": sum(1 for row in report["specs"] if row["loaded"]),
        "ok": sum(1 for row in report["specs"] if row.get("ok")),
        "problems": failures,
        "plannedRequests": sum(row.get("budget", {}).get("maxRequests", 0)
                              for row in report["specs"]),
    }
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "fx2-dryrun.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"{'spec':28} {'loaded':7} {'pins':6} {'preflight':10} problems")
    for row in report["specs"]:
        pins_ok = all(pin["ok"] for pin in row.get("pins", []))
        pre_ok = all(entry["ok"] for entry in row.get("preflight", []))
        print(f"{row.get('label', Path(row['spec']).stem):28} "
              f"{str(row['loaded']):7} {str(pins_ok):6} {str(pre_ok):10} "
              f"{'; '.join(row['problems'])[:90]}")
    print(json.dumps(report["totals"], ensure_ascii=False))
    return 1 if failures else 0


def case_dirs(scenario: str, label: str) -> tuple:
    artifacts = ARTIFACTS[scenario]
    sample = label.split("-", 1)[1] if scenario in ("T04", "T05") else label.split("-", 1)[1]
    root = artifacts / sample
    return root / "green", root / "red"


def extra_green_dirs(scenario: str, label: str) -> Path:
    """Correct artifacts that must stay green but are not the reference drawing."""
    sample = label.split("-", 1)[1]
    return ARTIFACTS[scenario] / sample / "green-extra"


def selfcheck(only: str | None, fast: bool) -> int:
    report = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "mode": "selfcheck",
        "realProviderCalls": 0,
        "note": ("the verifier is the only process started here; no provider is contacted "
                 "and no model runs"),
        "cases": [],
    }
    python = None
    for path in spec_paths():
        if only and only not in path.parts:
            continue
        spec = h0c_spec.load(path)
        stale = spec.stale_pins()
        green, red = case_dirs(spec.scenario, spec.label)
        python = spec.raw["oracle"].get("python") or sys.executable
        runs = [("green", str(green), 0, [])]
        for case_dir in sorted(red.iterdir()) if red.is_dir() else []:
            meta = json.loads((case_dir / "CASE.json").read_text(encoding="utf-8"))
            runs.append((f"red:{meta['id']}", str(case_dir), 1, meta["expect"]))
        extra = extra_green_dirs(spec.scenario, spec.label)
        for case_dir in sorted(extra.iterdir()) if extra.is_dir() else []:
            meta = json.loads((case_dir / "CASE.json").read_text(encoding="utf-8"))
            runs.append((f"green-extra:{meta['id']}", str(case_dir), 0, meta["expect"]))
        for kind, workspace, expected_exit, expected_ids in runs:
            command = render(spec, workspace)
            if fast and spec.scenario == "T05":
                command.append("--skip-reopen")
            started = time.time()
            outcome = subprocess.run(command, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=1800)
            elapsed = round(time.time() - started, 1)
            try:
                verdict = json.loads(outcome.stdout)
            except ValueError:
                verdict = {}
            failed = verdict.get("failed") or []
            ok = outcome.returncode == expected_exit
            if expected_ids:
                ok = ok and all(check in failed for check in expected_ids)
            else:
                ok = ok and not failed
            record = {
                "label": spec.label,
                "scenario": spec.scenario,
                "sample": spec.sample,
                "kind": kind,
                "workspace": workspace,
                "command": command,
                "exitCode": outcome.returncode,
                "expectedExitCode": expected_exit,
                "expectedFailedChecks": expected_ids,
                "failedChecks": failed,
                "verdict": verdict.get("verdict"),
                "checks": [{"id": row["id"], "status": row["status"], "detail": row["detail"]}
                           for row in verdict.get("checks", [])],
                "seconds": elapsed,
                "ok": ok,
                "stalePins": stale,
                "stderrTail": (outcome.stderr or "").strip()[-400:],
            }
            report["cases"].append(record)
            target = EVIDENCE / spec.scenario / spec.sample / (kind.replace(":", "-") + ".json")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps({**record, "rawStdout": outcome.stdout},
                                         ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            record["evidence"] = str(target)
            print(f"{'OK  ' if ok else 'FAIL'} {spec.label:22} {kind:34} "
                  f"exit {outcome.returncode} (want {expected_exit}) "
                  f"failed={failed} {elapsed}s")

    greens = [case for case in report["cases"] if case["kind"].startswith("green")]
    reds = [case for case in report["cases"] if not case["kind"].startswith("green")]
    report["totals"] = {
        "green": len(greens),
        "greenOk": sum(1 for case in greens if case["ok"]),
        "red": len(reds),
        "redOk": sum(1 for case in reds if case["ok"]),
        "seconds": round(sum(case["seconds"] for case in report["cases"]), 1),
        "realProviderCalls": 0,
    }
    (EVIDENCE / "fx2-selfcheck.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["totals"], ensure_ascii=False))
    print(f"evidence: {EVIDENCE}")
    return 0 if report["totals"]["greenOk"] == len(greens) and \
        report["totals"]["redOk"] == len(reds) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--selfcheck", action="store_true")
    parser.add_argument("--only", default=None, help="t04 / t05 / t06")
    parser.add_argument("--fast", action="store_true", help="skip the LibreOffice reopen")
    args = parser.parse_args(argv)
    if args.selfcheck:
        return selfcheck(args.only, args.fast)
    return dry_run(args.only)


if __name__ == "__main__":
    sys.exit(main())
