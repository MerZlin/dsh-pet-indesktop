"""`eval` CLI: validate | selftest | run | compare.

`xtask` parses the arguments and routes here; the judges and the runners stay in Python,
because rewriting a working verifier into Rust would be a second implementation of the
same rule and the two would drift (plan §C3, xtask row).

Exit codes are the contract:
    0   everything the command was asked to prove held
    1   something did not hold (stale pin, unreadable spec, failed cell, differing runs)
    2   the command could not be run as asked (unknown suite, empty manifest, no profile)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from . import (bundle, core, harness_identity, pool, profile as profile_module, runner,
               spec as spec_module, verify)

DEFAULT_MANIFEST = "eval/suites/release45.json"

MANIFEST_REQUIRED = ("manifestId", "suites")


def _repo_root() -> Path:
    return pool.REPO_ROOT


def _resolve_manifest(value: str | None) -> Path:
    if value:
        path = Path(value)
        return path if path.is_absolute() else (_repo_root() / path)
    return _repo_root() / DEFAULT_MANIFEST


def _display_path(path: Path) -> str:
    """A stable name for a spec, whether it lives under `eval/` or in a test directory."""
    path = Path(path)
    try:
        return str(path.relative_to(pool.EVAL_ROOT)).replace("\\", "/")
    except ValueError:
        return path.name


def _resolve_out(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (_repo_root() / path)


# ------------------------------------------------------------------------- validate
def validate_manifest(manifest_path: Path) -> tuple:
    """Schema-check a manifest and every suite it names."""
    problems = []
    if not manifest_path.is_file():
        return None, [f"manifest {manifest_path} does not exist"]
    try:
        manifest = core.read_json(manifest_path)
    except ValueError as error:
        return None, [f"manifest {manifest_path} is not JSON: {error}"]
    for key in MANIFEST_REQUIRED:
        if key not in manifest:
            problems.append(f"manifest: missing {key}")
    suites = manifest.get("suites") or []
    if not suites:
        problems.append("manifest: suites is empty, so nothing would be judged")
    if len(set(suites)) != len(suites):
        problems.append("manifest: duplicate suite ids")
    for suite_id in suites:
        try:
            suite = runner.load_suite(suite_id)
        except runner.SuiteError as error:
            problems.append(str(error))
            continue
        if not suite.get("title"):
            problems.append(f"{suite_id}: no title")
        version = suite.get("pinVersion")
        if version is None:
            problems.append(f"{suite_id}: no pinVersion, so its pins cannot be verified")
        elif version not in core.DIGEST_VERSIONS:
            problems.append(f"{suite_id}: pinVersion {version!r} is unknown")
        try:
            specs = runner.suite_specs(suite)
        except runner.SuiteError as error:
            problems.append(str(error))
            continue
        expected = (suite.get("expected") or {}).get("cells")             or (suite.get("expected") or {}).get("specs")
        if expected is not None and specs and len(specs) != int(expected):
            problems.append(
                f"{suite_id}: expected {expected} cells but {len(specs)} specs matched"
            )
        declared_cases = (suite.get("expected") or {}).get("cases")
        steps = suite.get("steps") or []
        if declared_cases is not None and steps and not suite.get("adapter") \
                and not [step for step in steps if step.get("counts")]:
            problems.append(
                f"{suite_id}: declares expected.cases={declared_cases} but no step declares "
                "`counts`, so the declaration is never compared with what runs"
            )
    return manifest, problems


def validate_specs(manifest: dict) -> tuple:
    """Read every spec and re-derive every pin. A stale pin is a failure, not a warning."""
    report = []
    problems = []
    for suite_id in manifest["suites"]:
        try:
            suite = runner.load_suite(suite_id)
        except runner.SuiteError as error:
            problems.append(str(error))
            continue
        version = suite.get("pinVersion")
        try:
            paths = runner.suite_specs(suite)
        except runner.SuiteError as error:
            problems.append(str(error))
            continue
        if not paths:
            continue
        blocked = {Path(item["spec"]).name: item for item in suite.get("blocked") or []}
        loadable = [path for path in paths if Path(path).name not in blocked]
        loaded, load_problems = spec_module.load_many(loadable)
        for path in paths:
            entry = blocked.get(Path(path).name)
            if entry is None:
                continue
            try:
                spec_module.load(path)
            except spec_module.SpecError:
                continue
            problems.append(f"{entry['spec']}: declared blocked but reads cleanly; "
                            "un-block it instead of leaving a stale exemption")
        problems.extend(load_problems)
        stale = []
        unversioned = 0
        for spec in loaded:
            rows = spec.pins(version)
            if not rows:
                problems.append(f"{spec.path.name}: pins nothing, so it cannot notice drift")
            for row in rows:
                if row["ok"]:
                    continue
                entry = {
                    "spec": _display_path(spec.path),
                    "cell": spec.cell_id,
                    "what": row["what"],
                    "source": row["source"],
                    "why": row.get("why"),
                    "pinned": row.get("pinned"),
                    "actual": row.get("actual"),
                }
                # Only present when `PET_HARNESS_BIN` redirected the canonical build: the
                # path the spec still spells, beside the one that was actually re-read.
                if row.get("declaredSource"):
                    entry["declaredSource"] = row["declaredSource"]
                stale.append(entry)
        report.append({
            "suiteId": suite_id,
            "blocked": [entry["spec"] for entry in blocked.values()],
            "pinVersion": version,
            "legacyPinVersion": core.is_legacy(version),
            "specs": len(loaded),
            "stale": len(stale),
            "staleDetail": stale[:20],
        })
        if stale:
            problems.append(f"{suite_id}: {len(stale)} of {len(loaded)} specs have a stale pin")
    return report, problems


def cmd_validate(args) -> int:
    manifest_path = _resolve_manifest(args.manifest)
    manifest, manifest_problems = validate_manifest(manifest_path)
    payload = {"command": "validate", "manifest": str(manifest_path), "problems": []}
    if manifest is None:
        payload["problems"] = manifest_problems
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2
    suites, spec_problems = validate_specs(manifest)
    payload["suites"] = suites
    payload["problems"] = manifest_problems + spec_problems
    payload["specCount"] = sum(item["specs"] for item in suites)
    payload["staleCount"] = sum(item["stale"] for item in suites)
    payload["ok"] = not payload["problems"]

    # Exclusions are reported, never silent: a fixture edited under an excluded directory
    # would otherwise move no digest at all.
    excluded = 0
    for suite_id in manifest["suites"]:
        try:
            paths = runner.suite_specs(runner.load_suite(suite_id))
        except runner.SuiteError:
            continue
        for path in paths:
            try:
                raw = core.read_json(path)
            except (OSError, ValueError):
                continue
            source = Path((raw.get("fixture") or {}).get("source") or "")
            if source.is_dir():
                excluded += len(core.exclusions(source))
    payload["excludedPaths"] = excluded

    # Which bytes these pins were re-read against, when `PET_HARNESS_BIN` moved the slot.
    # Absent from the payload when the entry is unset, so the old report is byte-identical.
    if harness_identity.configured():
        payload["binaryEntry"] = harness_identity.identity()
        payload["binaryEntry"]["pinsResolvedThrough"] = harness_identity.ENV_VAR

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


# ------------------------------------------------------------------------- selftest
def cmd_selftest(args) -> int:
    manifest = runner.load_manifest(_resolve_manifest(args.manifest))
    out = _resolve_out(args.out)
    try:
        result = runner.run_suite(args.suite, out_dir=out, manifest=manifest,
                                  mode="selftest", timeout=args.timeout)
    except runner.SuiteError as error:
        print(f"eval selftest: {error}", file=sys.stderr)
        return 2
    summary = result["summary"]
    payload = {
        "suiteId": result["suiteId"],
        "planned": summary["planned"],
        "produced": summary["produced"],
        "passed": summary["passed"],
        "failed": summary["failed"],
        "stale": summary["stale"],
        "skipped": summary["skipped"],
        "infraInvalid": summary["infraInvalid"],
        "unexecuted": summary["unexecuted"],
        "plannedCases": result.get("plannedCases"),
        "cases": result.get("cases"),
        "steps": [{"id": step["id"], "status": step["status"], "exitCode": step["exitCode"],
                   "seconds": step["seconds"], "mismatch": step["expectMismatch"],
                   "counts": step.get("counts") or {},
                   "countMismatch": step.get("countMismatch") or []}
                  for step in result["steps"]],
        "failedSteps": result["failedSteps"],
        "exitCode": result["exitCode"],
        "out": str(out),
    }
    if summary["planned"]:
        payload["successRate"] = round(summary["successRate"], 4)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return result["exitCode"] if isinstance(result["exitCode"], int) else 1


# ------------------------------------------------------------------------------ run
#: Why `run` refused to start, as codes rather than sentences: a caller has to be able to
#: tell "no budget" from "unknown suite" without reading English, and a test that asserts a
#: code cannot be satisfied by a reworded message.
REFUSALS = {
    "profile-required": "a real turn spends money, so it must be told which configuration "
                        "to spend against: pass --profile",
    "profile-unknown": "the named profile does not exist (see eval/profiles/)",
    "profile-invalid": "the profile cannot be used as written",
    "budget-required": "state the request ceiling with --budget-requests; an unstated "
                       "ceiling is an unbounded spend",
    "wall-clock-required": "state the wall clock with --wall-clock-ms",
    "suite-mode-unsupported": "this suite does not declare the `run` mode",
    "suite-unknown": "no such suite",
    "binary-path-invalid": "PET_HARNESS_BIN does not name an executable file; unset it to "
                           "grade the default build",
}


def _refuse(reason: str, detail: str, *, suite_id=None) -> int:
    """A refusal is a payload with a reason code, on stdout, plus a sentence for a human."""
    print(json.dumps({"command": "run", "ok": False, "reason": reason,
                      "detail": detail, "suiteId": suite_id},
                     ensure_ascii=False, indent=2))
    print(f"eval run: refusing to start ({reason}). {detail}.", file=sys.stderr)
    return 2


def cmd_run(args) -> int:
    if not args.profile:
        return _refuse("profile-required", REFUSALS["profile-required"],
                       suite_id=args.suite)
    if not args.budget_requests or int(args.budget_requests) < 1:
        return _refuse("budget-required", REFUSALS["budget-required"], suite_id=args.suite)
    if not args.wall_clock_ms or int(args.wall_clock_ms) < 1000:
        return _refuse("wall-clock-required", REFUSALS["wall-clock-required"],
                       suite_id=args.suite)
    try:
        profile_path = profile_module.resolve_ref(args.profile)
        profile = profile_module.load_profile(str(profile_path))
    except profile_module.ProfileError as error:
        # `ProfileError` states its own code as the prefix, so the caller gets the same
        # reason whether the refusal happened here or in the loader.
        text = str(error)
        code = text.split(":", 1)[0]
        reason = code if code in REFUSALS else "profile-invalid"
        return _refuse(reason, text, suite_id=args.suite)
    try:
        suite = runner.load_suite(args.suite, runner.load_manifest(
            _resolve_manifest(args.manifest)))
    except runner.SuiteError as error:
        text = str(error)
        reason = "suite-unknown" if "unknown suite" in text else "suite-mode-unsupported"
        return _refuse(reason, text, suite_id=args.suite)
    if "run" not in (suite.get("modes") or []):
        return _refuse(
            "suite-mode-unsupported",
            f"suite {args.suite} declares modes {suite.get('modes')}; `run` spawns a turn "
            "and that is a different permission from a fixture gate",
            suite_id=args.suite)

    out = _resolve_out(args.out)
    params = {"profile": str(profile_path),
              "budgetRequests": int(args.budget_requests),
              "wallClockMs": int(args.wall_clock_ms)}
    try:
        result = runner.run_suite(
            args.suite, out_dir=out, mode="run", timeout=args.timeout, params=params,
            record={"profile": profile.record(),
                    "budget": {"requestsRequested": int(args.budget_requests),
                               "wallClockMs": int(args.wall_clock_ms)},
                    "surface": args.surface})
    except runner.SuiteError as error:
        return _refuse("suite-mode-unsupported", str(error), suite_id=args.suite)

    cells = result.get("cells") or []
    payload = {
        "command": "run",
        "ok": result["exitCode"] == 0,
        "suiteId": result["suiteId"],
        "mode": result["mode"],
        "level": result.get("level"),
        "surface": args.surface,
        "profile": profile.record(),
        "budget": {"requestsRequested": int(args.budget_requests),
                   "wallClockMs": int(args.wall_clock_ms)},
        "exitCode": result["exitCode"],
        "summary": result["summary"],
        "cells": cells,
        "realProviderCalls": (result.get("providerCalls")
                              if isinstance(result.get("providerCalls"), int) else
                              sum(int(cell.get("realProviderCalls") or 0) for cell in cells)),
        "tapRequests": sum(int(cell.get("tapRequests") or 0) for cell in cells),
        "failedSteps": result["failedSteps"],
        "out": str(out),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return result["exitCode"] if isinstance(result["exitCode"], int) else 1


# -------------------------------------------------------------------------- compare
def _load_run(value: str) -> dict:
    """Load either an eval bundle or a historical evidence scoreboard, read-only."""
    path = _resolve_out(value)
    if path.is_dir():
        if not (path / "result.json").is_file():
            raise runner.SuiteError(f"{path} is not a run bundle (no result.json)")
        ok, problems = bundle.verify_bundle(path)
        if not ok:
            raise runner.SuiteError(f"{path} is not a valid bundle: {problems}")
        result = core.read_json(path / "result.json")
        result.setdefault("source", "eval-bundle")
        result.setdefault("path", str(path))
        return result
    if path.is_file():
        return bundle.import_legacy(path)
    raise runner.SuiteError(f"{path} is neither a bundle directory nor a scoreboard file")


def _expected_improvement_check(path: str | None, diff: dict) -> dict | None:
    if not path:
        return None
    ledger_path = _resolve_out(path)
    try:
        ledger = core.read_json(ledger_path)
    except (OSError, ValueError) as error:
        raise runner.SuiteError(f"expected-improvements ledger {ledger_path}: {error}") from error
    if not isinstance(ledger, dict):
        raise runner.SuiteError(f"expected-improvements ledger {ledger_path} must be an object")
    entries = ledger.get("improvements")
    if not isinstance(entries, list) or not entries or any(
            not isinstance(entry, dict) or not isinstance(entry.get("cellId"), str)
            or not entry["cellId"].strip() for entry in entries):
        raise runner.SuiteError(f"expected-improvements ledger {ledger_path} has no improvements")
    expected = {entry.get("cellId"): entry for entry in entries}
    actual = {row["cellId"]: row for row in diff.get("differences") or []}
    missing = sorted(set(actual) - set(expected))
    extra = sorted(set(expected) - set(actual))
    invalid = []
    if len(expected) != len(entries):
        invalid.append({"error": "duplicate cellId in ledger"})
    for cell_id, entry in expected.items():
        if entry.get("from") != verify.FAIL or entry.get("to") != verify.PASS:
            invalid.append({"cellId": cell_id, "error": "only fail-to-pass improvements are allowed"})
        row = actual.get(cell_id)
        if not row:
            continue
        if row.get("left") != entry.get("from") or row.get("right") != entry.get("to"):
            invalid.append({"cellId": cell_id, "actual": row,
                            "expected": {"left": entry.get("from"), "right": entry.get("to")}})
        if not entry.get("reason") or not entry.get("evidence"):
            invalid.append({"cellId": cell_id, "error": "missing reason or evidence pointer"})
    return {"path": str(ledger_path), "evidence": ledger.get("evidence"),
            "expected": len(entries), "actual": len(actual), "missing": missing,
            "extra": extra, "invalid": invalid,
            "ok": not missing and not extra and not invalid}


def cmd_compare(args) -> int:
    try:
        left = _load_run(args.left)
        right = _load_run(args.right)
    except runner.SuiteError as error:
        print(f"eval compare: {error}", file=sys.stderr)
        return 2
    diff = verify.compare(left.get("cells") or [], right.get("cells") or [],
                          left_name="left", right_name="right")
    verdict = verify.two_arm(left.get("cells") or [], right.get("cells") or [],
                             left_name="left", right_name="right")
    statistical_verdict = verdict
    try:
        expected = _expected_improvement_check(getattr(args, "expected_improvements", None), diff)
    except runner.SuiteError as error:
        print(f"eval compare: {error}", file=sys.stderr)
        return 2
    if expected:
        ledger = core.read_json(_resolve_out(args.expected_improvements))
        baseline = _resolve_out(args.left)
        pinned = ledger.get("leftSha256")
        if not pinned or not baseline.is_file() or hashlib.sha256(baseline.read_bytes()).hexdigest() != pinned:
            expected["invalid"].append({"error": "historical baseline SHA-256 does not match ledger"})
            expected["ok"] = False
        verdict = dict(verdict)
        verdict["reasons"] = list(verdict["reasons"])
        if not expected["ok"]:
            verdict["verdict"] = verify.FAIL
            verdict["reasons"].append("expected-improvements ledger does not exactly match the differences")
        elif (not verdict["losses"] and not any(verdict["unjudged"].values())
              and all(row.get("status") == verify.PASS for row in right.get("cells") or [])):
            verdict["verdict"] = "improved"
            verdict["reasons"].append(
                "all cells remain judged; every candidate cell passes; the ledger accounts for every fail-to-pass difference")
    payload = {
        "command": "compare",
        "left": {"path": left.get("path"), "source": left.get("source"),
                 "planned": left.get("planned"), "summary": left.get("summary")},
        "right": {"path": right.get("path"), "source": right.get("source"),
                  "planned": right.get("planned"), "summary": right.get("summary")},
        "diff": diff,
        "expectedImprovements": expected,
        "verdict": verdict,
        "statisticalVerdict": statistical_verdict,
        "note": ("statistical thresholds are unchanged; improved is a deterministic fixture "
                 "comparison with every difference covered by the explicit ledger, not a statistical rate claim"),
    }
    if args.out:
        core.write_json(_resolve_out(args.out), payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if verdict["verdict"] in (verify.PASS, "improved") else 1


# ----------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eval", description="Harness eval assets")
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="schema + pin freshness; stale is a failure")
    validate.add_argument("--manifest", default=None)
    validate.set_defaults(func=cmd_validate)

    selftest = sub.add_parser("selftest", help="run a suite with fixtures and local servers only")
    selftest.add_argument("--suite", required=True)
    selftest.add_argument("--out", required=True)
    selftest.add_argument("--manifest", default=None)
    selftest.add_argument("--timeout", type=int, default=3600)
    selftest.set_defaults(func=cmd_selftest)

    run = sub.add_parser(
        "run", help="spawn real turns through a profile, under a stated budget")
    run.add_argument("--suite", required=True)
    run.add_argument("--surface", default="cli", choices=("cli", "headless", "gui", "package"),
                     help="recorded with the run; the branch this build drives is `cli`")
    run.add_argument("--profile", default=None,
                     help="a profile id under eval/profiles/ or a path to one")
    run.add_argument("--budget-requests", type=int, default=None,
                     help="hard ceiling on model requests for the whole run")
    run.add_argument("--wall-clock-ms", type=int, default=None,
                     help="hard wall clock for the whole run, in milliseconds")
    run.add_argument("--out", required=True)
    run.add_argument("--manifest", default=None)
    run.add_argument("--timeout", type=int, default=7200)
    run.set_defaults(func=cmd_run)

    compare = sub.add_parser("compare", help="diff two runs, or a run against historical evidence")
    compare.add_argument("--left", required=True)
    compare.add_argument("--right", required=True)
    compare.add_argument("--out", default=None)
    compare.add_argument("--expected-improvements", default=None,
                         help="ledger that explicitly accounts for observed improvements")
    compare.set_defaults(func=cmd_compare)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except harness_identity.BinaryPathError as error:
        # `PET_HARNESS_BIN` names something that cannot be the harness binary. That is
        # "could not run as asked" (2), not "the eval is red" (1): nothing was graded.
        # The sentence names the variable and the value the caller set -- no other entry
        # from the environment ever reaches this message.
        print(json.dumps({"command": args.command, "ok": False,
                          "reason": error.reason, "detail": error.detail,
                          "env": harness_identity.ENV_VAR, "value": error.raw},
                         ensure_ascii=False, indent=2))
        print(f"eval {args.command}: refusing to start ({error.reason}). {error}.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
