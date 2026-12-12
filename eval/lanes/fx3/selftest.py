"""Run the whole lane: every sample green, every counter-example red, and say so with codes.

    python selftest.py            # the full matrix (about 6-8 minutes, no provider calls)
    python selftest.py --only green
    python selftest.py --only gates --plan /tmp/planted.json --evidence /tmp/evidence

What it does, and what each part is evidence for:

* **green matrix** — each of the twelve runnable specs is run for real (`--surface fake`:
  H0-B's scripted endpoint answers, the harness, the tools, the store and the wire are all
  real) and then graded by the spec's own verifier. A green cell means the verifier's exit
  code was 0 *and* every battery passed.
* **red matrix** — eleven counter-examples (`lib/mutants.py`) are run against the same
  fixtures; each must make the verifier exit non-zero **and** fail the batteries it was
  built to trip. A counter-example that fails for another reason is reported as a miss.
* **blocked gate** — a spec carrying a `blocked` reason (planted in `.tmp`; every sample this
  lane ships is runnable) must be refused with exit 3, never graded as if it had criteria.
* **stale gate** — a spec with one pin deliberately flipped must be refused before running.

Nothing here reaches a provider: `realProviderCalls` is 0 by construction and is asserted
by counting the tap's requests against the fake endpoint's own log.

Three gates that make a row mean something
------------------------------------------
1. **Provenance.** `run_sample.py` exits 1 both when a sample ran and failed *and* when it
   refused to start (a label whose workspace already holds a run). The exit code alone
   therefore cannot say whether `runs/<label>/cell.json` was written by this invocation,
   and reading whatever sits at that path is how a counter-example was once reported
   `CAUGHT` from an afternoon run nobody made. So `run_sample()` stamps the file before
   and after the child: an unchanged stamp means the cell is somebody else's, the row is
   `infraInvalid`, and the relic is kept under `staleCell` instead of being graded.
2. **Exit codes that are verdicts.** A verifier that exited 2 (usage), 3 (environment) or
   never exited at all has not rejected anything, so those rows are infra-invalid too.
3. **The plan.** `plan.json` is read, not trusted: a plan whose spec list no longer
   enumerates the tree is refused before a single sample runs (exit 3, nothing written),
   and a plan whose binary digest has moved is reported as `plan-drift` and never quoted
   as this run's identity — the scoreboard carries the digest of the bytes on disk.

How many cases ran, and who reads the number
--------------------------------------------
The suite (`eval/suites/gate-fx3.json`) declares 22 cases and names the printed counts that
add up to it; `eval/runner.py` finds each of those keys in this script's stdout, sums them,
and reddens the run when the sum and the declaration disagree. The scoreboard file is
written for a reader who arrives later -- the runner is one process up and only ever sees
text on the pipe. So the counts have to survive as text, in a shape that does not depend on
this script's own pretty-printing: `totals()` below is that shape, and `COUNT_KEYS` is the
one place the key names live.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "lib"))
sys.path.insert(0, str(HERE.parents[2]))   # the repo root, for `eval.*`

import fx3_plan  # noqa: E402
import mutants as mutants_module  # noqa: E402
import util  # noqa: E402

from eval import harness_identity, verify  # noqa: E402

EVIDENCE = HERE / "evidence"
PLAN = HERE / "plan.json"
RUNS = HERE / "runs"
SPECS = HERE / "specs"

#: `run_sample.py`'s refusal code: nothing was run, or nothing was graded.
REFUSED = 3
#: This script's own refusal code: the plan does not enumerate the tree.
PLAN_DRIFTED = 3
#: Refusing to run under a label that already holds a run.
LABEL_CONFLICT = 4
#: The only exits a verifier may leave that mean it judged something: `lib/util.py`'s
#: convention. 2 is a usage error, 3 an environment error, and a crash or `None` is no
#: answer at all -- none of them is a verdict about the tree it was handed.
GRADED = (0, 1)


# ------------------------------------------------------------------------- provenance
def _cell_identity(path: Path):
    """Identity of a file's *bytes on disk right now*, or `None` when there is no file."""
    path = Path(path)
    if not path.is_file():
        return None
    status = path.stat()
    return (status.st_size, status.st_mtime_ns)


def _holds_a_run(run_dir: Path) -> bool:
    """Would a run labelled `run_dir.name` be graded from evidence that is already there?"""
    run_dir = Path(run_dir)
    if (run_dir / "cell.json").is_file():
        return True
    workspace = run_dir / "workspace"
    return workspace.is_dir() and any(workspace.rglob("*"))


def label_conflicts(labels, *, runs_root: Path | None = None) -> list:
    """The labels in `labels` whose run directory already holds a run."""
    runs_root = Path(runs_root) if runs_root is not None else RUNS
    return [label for label in labels if _holds_a_run(runs_root / label)]


def _relic(cell: dict) -> dict:
    """What an earlier invocation left behind, kept visible and labelled as not ours."""
    verifier = cell.get("verifier") or {}
    return {"label": cell.get("label"), "startedAt": cell.get("startedAt"),
            "verifierExit": verifier.get("exitCode"), "verdict": verifier.get("verdict")}


def run_sample(spec_path: Path, label: str, *, mutant: str | None = None,
               runs_root: Path | None = None) -> dict:
    """Run one sample and answer "is the cell on disk this invocation's?" as well.

    Returns `{result, cell, infra}`: the child's own record, the cell as read back, and a
    sentence when nothing may be graded from it. `infra` is set for the three ways a run
    can produce no cell of its own — a child that never returned an exit code, a refusal
    (blocked spec, drifted pin, or a label whose workspace already holds a run), and any
    other exit that left `cell.json` untouched.
    """
    runs_root = Path(runs_root) if runs_root is not None else RUNS
    cell_path = runs_root / label / "cell.json"
    before = _cell_identity(cell_path)
    argv = [util.python_exe(), str(HERE / "run_sample.py"), "--spec", str(spec_path),
            "--label", label, "--surface", "fake", "--runs-root", str(runs_root)]
    if mutant:
        argv += ["--mutant", mutant]
    result = util.run(argv, cwd=HERE, timeout=420)
    cell = util.read_json(cell_path) or {}
    infra = None
    if result.get("exitCode") is None:
        reason = "timed out" if result.get("timedOut") else "never spawned"
        infra = (f"run_sample.py returned no exit code ({reason}): "
                 "nothing was graded and no cell.json belongs to this invocation")
    elif _cell_identity(cell_path) == before:
        infra = (f"run_sample.py exited {result['exitCode']} and wrote no cell.json of its "
                 f"own; whatever is at {cell_path} belongs to an earlier run, so this "
                 "label has no verdict")
    return {"result": result, "cell": cell, "infra": infra}


def _unjudged(row: dict, reason: str, cell: dict) -> dict:
    """A row that graded nothing: no verdict borrowed, the relic kept and labelled."""
    return {**row, "status": verify.INFRA, "met": False, "infraInvalid": reason,
            "terminalState": None, "verifierExit": None, "verdict": None,
            "passed": None, "failed": None, "failedBatteries": None,
            "requestCount": None, "imageRequests": None, "usageMissing": None,
            "changedFiles": None, "elapsedSeconds": None, "leftoverAlive": None,
            "pinsOk": None, "verifierLog": "",
            "staleCell": _relic(cell) if cell else None}


def _not_a_verdict(row: dict) -> dict:
    """The cell is this run's, but its verifier never judged: a usage or environment error.

    The facts stay visible -- they are real measurements of a real run -- while the status
    says the row is neither a pass nor a rejection. Counting exit 2 or 3 as a red is the
    defect that made every FX1 counter-example look caught.
    """
    return {**row, "status": verify.INFRA, "met": False, "staleCell": None,
            "infraInvalid": (f"the verifier exited {row['verifierExit']!r}, which is not a "
                             "verdict (0 pass, 1 fail): nothing was judged either way")}


# ------------------------------------------------------------------------- the matrix
def green_row(spec_path: Path, label: str, *, runs_root: Path | None = None) -> dict:
    outcome = run_sample(spec_path, label, runs_root=runs_root)
    result = outcome.get("result") or {}
    cell = outcome.get("cell") or {}
    verifier = cell.get("verifier") or {}
    row = {"kind": "green", "label": label, "spec": spec_path.name,
           "sample": cell.get("sample"), "capability": cell.get("capability"),
           "runnerExit": result.get("exitCode"), "harnessExit": cell.get("returnCode"),
           "terminalState": (cell.get("harnessSummary") or {}).get("terminalState"),
           "verifierExit": verifier.get("exitCode"), "verdict": verifier.get("verdict"),
           "passed": verifier.get("passed"), "failed": verifier.get("failed"),
           "failedBatteries": verifier.get("failedBatteries"),
           "requestCount": (cell.get("tap") or {}).get("requestCount"),
           "imageRequests": (cell.get("tap") or {}).get("imageRequests"),
           "usageMissing": (cell.get("tap") or {}).get("usageMissing"),
           "changedFiles": cell.get("changedFiles"),
           "elapsedSeconds": cell.get("elapsedSeconds"),
           "leftoverAlive": (cell.get("leftoverProcesses") or {}).get("alive"),
           "pinsOk": all(item["ok"] for item in cell.get("pins") or []),
           "verifierLog": (verifier.get("stdoutTail") or "")}
    row["expected"] = "verifier exits 0 with every battery passing"
    if outcome.get("infra"):
        return _unjudged(row, outcome["infra"], cell)
    if row["verifierExit"] not in GRADED:
        return _not_a_verdict(row)
    row["met"] = (row["runnerExit"] == 0 and row["verifierExit"] == 0
                  and not row["failedBatteries"] and bool(row["pinsOk"]))
    row["status"] = verify.PASS if row["met"] else verify.FAIL
    row["infraInvalid"] = None
    row["staleCell"] = None
    return row


def red_row(mutant: str, spec_dir: Path, label: str, *,
            runs_root: Path | None = None) -> dict:
    spec_rel, must_fail, why = mutants_module.MUTANTS[mutant]
    spec_path = spec_dir / spec_rel
    outcome = run_sample(spec_path, label, mutant=mutant, runs_root=runs_root)
    result = outcome.get("result") or {}
    cell = outcome.get("cell") or {}
    verifier = cell.get("verifier") or {}
    row = {"kind": "red", "label": label, "mutant": mutant, "spec": spec_path.name,
           "proves": why, "mustFail": must_fail,
           "runnerExit": result.get("exitCode"), "harnessExit": cell.get("returnCode"),
           "verifierExit": verifier.get("exitCode"), "verdict": verifier.get("verdict"),
           "failedBatteries": verifier.get("failedBatteries"),
           "requestCount": (cell.get("tap") or {}).get("requestCount"),
           "imageRequests": (cell.get("tap") or {}).get("imageRequests"),
           "verifierLog": (verifier.get("stdoutTail") or "")}
    row["expected"] = f"verifier exits non-zero and {must_fail} fail"
    if outcome.get("infra"):
        return _unjudged(row, outcome["infra"], cell)
    if row["verifierExit"] not in GRADED:
        return _not_a_verdict(row)
    failed = row["failedBatteries"] or []
    row["met"] = (row["runnerExit"] == 1 and row["verifierExit"] == 1
                  and all(name in failed for name in must_fail))
    row["status"] = verify.PASS if row["met"] else verify.FAIL
    row["infraInvalid"] = None
    row["staleCell"] = None
    return row


def blocked_row(spec_path: Path, *, label: str = "blocked-probe") -> dict:
    """A spec given a `blocked` reason must be refused, never approximated into a run.

    The sample is planted in `.tmp` instead of being kept in the tree: every spec this lane
    ships is runnable now (`T08-S4` included — its search backend is declared locally, so it
    needs no key), and what still has to be pinned is the *mechanism*: a spec that says
    `blocked` for a real reason exits 3 with its reason, instead of being graded as if it had
    criteria.
    """
    raw = util.read_json(spec_path)
    raw["blocked"] = {"reason": "planted by selftest: the refusal path is what is under test"}
    probe = HERE / ".tmp" / "blocked-probe.json"
    util.write_json(probe, raw)
    result = util.run([util.python_exe(), str(HERE / "run_sample.py"), "--spec", str(probe),
                       "--label", label, "--surface", "fake"],
                      cwd=HERE, timeout=120)
    row = {"kind": "blocked", "spec": f"{spec_path.name} (planted blocked)",
           "runnerExit": result["exitCode"],
           "stderr": (result["stderr"] or "").strip()[:400],
           "expected": "refused with exit 3 and a reason"}
    row["met"] = row["runnerExit"] == REFUSED and "BLOCKED" in (result["stderr"] or "")
    row["status"] = verify.PASS if row["met"] else verify.FAIL
    return row


def stale_row(spec_path: Path, *, label: str = "stale-probe") -> dict:
    """One pin flipped: the runner must refuse rather than grade a moved oracle."""
    raw = util.read_json(spec_path)
    raw["oracle"]["fingerprint"] = "sha256:" + "0" * 64
    raw["oracle"]["fingerprints"] = {path: "sha256:" + "0" * 64
                                     for path in raw["oracle"].get("paths") or []}
    probe = HERE / ".tmp" / "stale-probe.json"
    util.write_json(probe, raw)
    result = util.run([util.python_exe(), str(HERE / "run_sample.py"), "--spec", str(probe),
                       "--label", label, "--surface", "fake"], cwd=HERE, timeout=120)
    row = {"kind": "stale", "spec": spec_path.name, "runnerExit": result["exitCode"],
           "stderr": (result["stderr"] or "").strip()[:400],
           "expected": "refused with exit 3 naming the drifted pin"}
    row["met"] = row["runnerExit"] == REFUSED and "drifted" in (result["stderr"] or "")
    row["status"] = verify.PASS if row["met"] else verify.FAIL
    return row


# ----------------------------------------------------------------------------- plan
def plan_state(plan_path: Path, spec_dir: Path) -> dict:
    """The plan on disk, and what it says about the tree it is read against.

    `declaredSha256` is what the plan claims; `actualSha256` is the digest of those bytes
    right now. Only the second may be quoted as this run's identity, and when they differ
    the scoreboard says so by name instead of quietly picking one.
    """
    plan = fx3_plan.read(plan_path)
    drift = fx3_plan.drift(plan, spec_dir)
    identity = harness_identity.identity(plan.get("harnessBinary") or None)
    declared = drift["binary"]["declaredSha256"]
    actual = drift["binary"]["actualSha256"]
    mismatch = None
    if not harness_identity.matches(declared, actual):
        mismatch = {"planSays": declared, "actual": actual,
                    "planBinary": drift["binary"]["declaredPath"],
                    "actualBinary": drift["binary"]["actualPath"],
                    "note": "hint only: a rebuilt binary is normal, and what gates a run "
                            "is each spec's own binaryFingerprint pin"}
    return {"plan": plan, "drift": drift, "identity": identity,
            "declared": declared, "actual": actual, "mismatch": mismatch}


def _scoreboard_name(only: str | None, prefix: str) -> str:
    """A partial run must not overwrite the full matrix's record.

    `--only gates` once replaced `scoreboard.json` with a file that had no green or red
    rows at all. A salted run (`--label-prefix`) writes its own file for the same reason.
    """
    if only is not None:
        return f"scoreboard-{only}.json"
    if prefix:
        return f"scoreboard-{prefix.rstrip('-')}.json"
    return "scoreboard.json"


#: The counting contract, one name per row group. `eval/suites/gate-fx3.json` declares these
#: three keys as the counts that make up `expected.cases`, and `eval/runner.py` reads them
#: off this script's stdout -- so a name that moves here and not there reddens the gate on a
#: matrix that ran perfectly. `eval/tests/test_eval_case_counts.py` holds the two ends equal.
COUNT_KEYS = {"greenCells": "green", "redCells": "red", "gateCells": "gates"}


def totals(summary: dict) -> dict:
    """The flat totals line: one integer per row group, plus the provider-call count.

    One line of plain `"key": <int>`, because that is all `eval/runner.py:_find_number()`
    reads on its way past: the grouped detail printed above it is a dict, and a count nested
    inside one cannot be found without a parser nobody wrote. The integers are *derived* from
    the groups rather than written out again -- the 2026-11-19 version of this line was a
    second hand-maintained dict, and when the pretty-printed groups replaced it the three
    counts the suite declares disappeared from stdout. `runs/repin-2026-11-21-after/gate-fx3/`
    is that run: every count `null`, the step failed, `counted: 0` against 22 declared.
    """
    return {**{key: summary[group]["cells"] for key, group in COUNT_KEYS.items()},
            "realProviderCalls": summary["realProviderCalls"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="run the T07/T08 matrix and the counter-examples")
    parser.add_argument("--only", choices=("green", "red", "gates"))
    parser.add_argument("--plan", default=str(PLAN))
    parser.add_argument("--evidence", default=str(EVIDENCE),
                        help="where the scoreboard is written (default: this lane's evidence/)")
    parser.add_argument("--label-prefix", default="",
                        help="salt for the run labels. `run_sample.py` refuses to reuse a label "
                             "whose workspace already holds a run (which is right: it must not "
                             "overwrite evidence), so a second matrix needs its own labels")
    args = parser.parse_args()
    prefix = args.label_prefix

    state = plan_state(Path(args.plan), SPECS)
    notes = fx3_plan.spec_set_drifted(state["drift"])
    if notes:
        # Grading a subset under the full matrix's name is the same sin `eval/runner.py`
        # refuses for a short cell matrix, so nothing is run and nothing is written.
        for note in notes:
            print(f"selftest: {note}", file=sys.stderr)
        print(f"selftest: refusing to grade a matrix {Path(args.plan).name} does not "
              "enumerate; run `python refresh_plan.py`", file=sys.stderr)
        return PLAN_DRIFTED
    plan = state["plan"]
    # The plan still marks `blocked` rows (other lanes have them); this one has none, so the
    # gate below plants its own rather than reading a sample that no longer exists.
    runnable = [Path(item["spec"]) for item in plan.get("specs") or []
                if not item.get("blocked")]

    if args.only in (None, "green", "red"):
        planned = [f"{prefix}green-{index:02d}-{spec_path.stem.lower()[:34]}"
                   for index, spec_path in enumerate(sorted(runnable), start=1)]
        planned += [f"{prefix}red-{index:02d}-{mutant.lower().replace('_', '-')}"
                    for index, mutant in enumerate(sorted(mutants_module.MUTANTS), start=1)]
        conflicts = label_conflicts(planned)
        if conflicts:
            # A reused label is refused by name before anything runs. Discovering it
            # afterwards is how the previous invocation's cell got graded as this one's.
            print(f"selftest: these labels already hold a run, so a matrix under them would "
                  f"be graded from evidence it did not produce: {', '.join(conflicts)}",
                  file=sys.stderr)
            print("selftest: nothing was run and nothing was written; pass "
                  "--label-prefix <salt> for a second matrix", file=sys.stderr)
            return LABEL_CONFLICT

    rows: list = []
    if args.only in (None, "green"):
        for index, spec_path in enumerate(sorted(runnable), start=1):
            label = f"{prefix}green-{index:02d}-{spec_path.stem.lower()[:34]}"
            sys.stdout.write(f"[green] {spec_path.name} ... ")
            sys.stdout.flush()
            row = green_row(spec_path, label)
            rows.append(row)
            print(f"{'OK' if row['met'] else row['status'].upper()} "
                  f"verifier={row['verdict']} exit={row['verifierExit']} "
                  f"requests={row['requestCount']}"
                  + (f" -- {row['infraInvalid']}" if row.get("infraInvalid") else ""))
    if args.only in (None, "red"):
        for index, mutant in enumerate(sorted(mutants_module.MUTANTS), start=1):
            label = f"{prefix}red-{index:02d}-{mutant.lower().replace('_', '-')}"
            sys.stdout.write(f"[red  ] {mutant} ... ")
            sys.stdout.flush()
            row = red_row(mutant, SPECS, label)
            rows.append(row)
            print(f"{'CAUGHT' if row['met'] else row['status'].upper()} "
                  f"failed={row['failedBatteries']}"
                  + (f" -- {row['infraInvalid']}" if row.get("infraInvalid") else ""))
    if args.only in (None, "gates"):
        # One planted blocked spec (the refusal mechanism) and one flipped pin: both are
        # refusals, and neither can be produced by running the matrix itself.
        row = blocked_row(min(runnable), label=f"{prefix}blocked-{min(runnable).stem[:30]}")
        rows.append(row)
        print(f"[block] planted blocked spec ... {'REFUSED' if row['met'] else 'MISS'}")
        row = stale_row(min(runnable), label=f"{prefix}stale-first-runnable")
        rows.append(row)
        print(f"[stale] flipped pin ... {'REFUSED' if row['met'] else 'MISS'}")

    if state["mismatch"]:
        mismatch = state["mismatch"]
        print(f"[plan-drift] {Path(args.plan).name} says {mismatch['planSays']}, "
              f"{mismatch['actualBinary']} hashes to {mismatch['actual']}")

    green = [row for row in rows if row["kind"] == "green"]
    red = [row for row in rows if row["kind"] == "red"]
    gates = [row for row in rows if row["kind"] in ("blocked", "stale")]
    summary = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "harnessBinary": state["identity"]["harnessBinary"],
        "harnessSha256": state["actual"],
        "planHarnessBinary": plan.get("harnessBinary"),
        "planHarnessSha256": state["declared"],
        "harnessBinaryMismatch": state["mismatch"],
        "planDrift": state["drift"],
        "realProviderCalls": 0,
        "green": {"cells": len(green), "passed": sum(1 for row in green if row["met"]),
                  "missed": [row["label"] for row in green if not row["met"]]},
        "red": {"cells": len(red), "caught": sum(1 for row in red if row["met"]),
                "missed": [row["mutant"] for row in red if not row["met"]]},
        "gates": {"cells": len(gates), "passed": sum(1 for row in gates if row["met"]),
                  "missed": [row["spec"] for row in gates if not row["met"]]},
        "planned": plan.get("totals"),
        "rows": rows,
    }
    evidence = Path(args.evidence)
    name = _scoreboard_name(args.only, prefix)
    util.write_json(evidence / name, summary)
    print(json.dumps({key: summary[key] for key in ("realProviderCalls", "green", "red", "gates")},
                     ensure_ascii=False, indent=1))
    print(f"scoreboard: {evidence / name}")
    # The counting contract: the numbers the suite's `counts` names, on one line, in the
    # shape `eval/runner.py` looks for. Printed whether or not the matrix passed -- a run
    # that failed still has to say how many cases it accounted for.
    print(json.dumps(totals(summary), ensure_ascii=False))
    ok = (summary["green"]["passed"] == summary["green"]["cells"]
          and summary["red"]["caught"] == summary["red"]["cells"]
          and summary["gates"]["passed"] == summary["gates"]["cells"])
    print("SELFTEST:", "pass" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
