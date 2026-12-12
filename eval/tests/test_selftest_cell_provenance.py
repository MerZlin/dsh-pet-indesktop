"""A run label that already holds a run must never be graded as *this* run's result.

`run_sample.py` refuses to reuse a label: if `runs/<label>/workspace` already holds files
it exits 1 and writes nothing. But 1 is also what it exits when the sample really ran and
failed, so the exit code alone cannot say which happened. `selftest.green_row()` /
`red_row()` read `runs/<label>/cell.json` without asking, and a reused label therefore got
graded from the *previous* invocation's cell:

    [red  ] T07-fake-extension ... CAUGHT        (0.35 s; the sample was never run)

so a counter-example was reported caught, and a green row carried `verifierExit: 0` /
`verdict: pass` belonging to the 15:52 run that afternoon.

Two kinds of test here:

* `test_a_frozen_*` read run directories this tree already holds from an earlier matrix
  (2026-11-17 15:52 and 15:54). Nothing is written into them -- `run_sample.py` refuses and
  stops -- and they are skipped with a reason on a tree that never ran the matrix.
* the rest plant their own run directory in `tmp_path` and pass `runs_root=`, so the
  refusal still comes from `run_sample.py` while nothing lands in `lanes/fx3/runs/`.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from eval import pool, verify

REPO = pool.REPO_ROOT
FX3 = REPO / "eval" / "lanes" / "fx3"
RUNS = FX3 / "runs"
SPECS = FX3 / "specs"
GREEN_SPEC = SPECS / "T07" / "T07-S1-midturn-plate.json"

#: `T07-fake-extension` must trip exactly these two batteries (`lib/mutants.py`).
MUTANT = "T07-fake-extension"
MUTANT_BATTERIES = ["plate-unsealed", "wire-image-late"]

#: Labels an earlier matrix left behind. `run_sample.py` refuses them for good, so the
#: cells under them cannot change.
FROZEN_RED = "gate-fx3-red-02-t07-fake-extension"
FROZEN_GREEN = "gate-fx3-green-01-t07-s1-midturn-plate"

_MODULE = None


def ctl():
    """The lane's selftest module, loaded by path: `fx3` ships no package."""
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("fx3_selftest_under_test",
                                                      FX3 / "selftest.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE


def _skip_if_absent(label: str) -> None:
    if not (RUNS / label / "cell.json").is_file():
        pytest.skip(f"runs/{label} is not in this tree, so there is no relic to be misread")


def _passing_verifier() -> dict:
    return {"ran": True, "exitCode": 0, "verdict": "pass",
            "passed": ["plate-unsealed", "wire-image-late"], "failed": 0,
            "failedBatteries": [], "stdoutTail": "PASS"}


def _failing_verifier() -> dict:
    return {"ran": True, "exitCode": 1, "verdict": "fail", "passed": [], "failed": 2,
            "failedBatteries": list(MUTANT_BATTERIES), "stdoutTail": "FAIL"}


def _cell(verifier: dict) -> dict:
    return {"scenario": "T07", "sample": "T07-S1", "attempt": "attempt-1",
            "capability": "T07", "startedAt": "2026-11-16T01:29:57", "elapsedSeconds": 1.605,
            "surface": "fake", "returnCode": 0,
            "harnessSummary": {"terminalState": "finished"},
            "tap": {"requestCount": 6, "imageRequests": [], "usageMissing": []},
            "changedFiles": ["out/plate.png"],
            "leftoverProcesses": {"alive": False}, "expectationMet": True,
            "pins": [{"what": "verifier", "ok": True}], "verifier": verifier}


def _blocked_spec(root: Path) -> Path:
    """A spec carrying a `blocked` reason, planted beside the run it is supposed to prevent.

    Every spec this lane ships is runnable (`T08-S4` included: its search backend is
    declared locally and needs no key), so the refusal is exercised on a spec written for
    the purpose rather than on a sample that is no longer exempt.
    """
    raw = json.loads(GREEN_SPEC.read_text(encoding="utf-8"))
    raw["blocked"] = {"reason": "planted: exit 3 must mean nothing was graded"}
    path = root / "blocked-probe.json"
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _plant(root: Path, label: str, verifier: dict) -> Path:
    """A run directory exactly as an earlier invocation leaves it, `cell.json` included."""
    run_dir = root / label
    (run_dir / "workspace").mkdir(parents=True)
    (run_dir / "workspace" / "sensorpipe.py").write_text(
        "# the earlier run's workspace\n", encoding="utf-8")
    cell = {"label": label, **_cell(verifier)}
    (run_dir / "cell.json").write_text(json.dumps(cell, indent=1), encoding="utf-8")
    return run_dir


# --------------------------------------------------------------- the frozen relics
def test_a_frozen_red_cell_is_not_a_caught_counterexample():
    """The false green: a refusal and a failed sample both exit 1, so the relic was read."""
    _skip_if_absent(FROZEN_RED)

    row = ctl().red_row(MUTANT, SPECS, FROZEN_RED)

    assert row["met"] is False, ("a sample that was never run was reported caught: "
                                 + json.dumps(row, ensure_ascii=False)[:900])
    assert row["status"] == verify.INFRA
    assert row["infraInvalid"] and "cell.json" in row["infraInvalid"]


def test_a_frozen_green_cell_does_not_lend_its_verdict():
    """The same relic, green side: an old run's `pass` was shown as this run's verdict."""
    _skip_if_absent(FROZEN_GREEN)

    row = ctl().green_row(GREEN_SPEC, FROZEN_GREEN)

    assert row["verifierExit"] is None, ("an earlier run's verdict was presented as this "
                                         "run's: " + json.dumps(row, ensure_ascii=False)[:900])
    assert row["met"] is False
    assert row["status"] == verify.INFRA
    assert row["staleCell"]["verifierExit"] == 0, "the relic stays visible, labelled as one"


# ------------------------------------------------------------ planted run directories
def test_a_reused_label_is_not_a_caught_counterexample(tmp_path):
    label = "planted-red-01"
    _plant(tmp_path, label, _failing_verifier())

    row = ctl().red_row(MUTANT, SPECS, label, runs_root=tmp_path)

    assert row["status"] == verify.INFRA, json.dumps(row, ensure_ascii=False, indent=1)
    assert row["met"] is False, "a sample that was never run cannot be caught"
    assert row["infraInvalid"] and "cell.json" in row["infraInvalid"]
    assert row["failedBatteries"] is None, \
        "the earlier run's batteries are not this run's verdict"
    assert row["staleCell"]["verifierExit"] == 1, "the relic is kept, and labelled as one"


def test_a_reused_label_is_not_a_passing_green_sample(tmp_path):
    label = "planted-green-01"
    _plant(tmp_path, label, _passing_verifier())

    row = ctl().green_row(GREEN_SPEC, label, runs_root=tmp_path)

    assert row["status"] == verify.INFRA, json.dumps(row, ensure_ascii=False, indent=1)
    assert row["met"] is False
    assert row["verifierExit"] is None, "this run has no verifier exit code; the old one's is not it"
    assert row["verdict"] is None
    assert row["staleCell"]["startedAt"] == "2026-11-16T01:29:57"


def test_a_refusal_is_not_a_failed_sample(tmp_path):
    """Exit 3 (blocked spec, drifted pin) means nothing was graded -- not that it went red."""
    row = ctl().green_row(_blocked_spec(tmp_path), "planted-blocked-01", runs_root=tmp_path)

    assert row["status"] == verify.INFRA, json.dumps(row, ensure_ascii=False, indent=1)
    assert row["met"] is False
    assert "3" in (row["infraInvalid"] or ""), row["infraInvalid"]


def test_a_label_that_already_holds_a_run_is_a_conflict(tmp_path):
    """Reuse is refused by name before anything runs, not discovered afterwards."""
    label = "planned-label-01"
    _plant(tmp_path, label, _passing_verifier())

    lane = ctl()
    assert lane.label_conflicts([label], runs_root=tmp_path) == [label]
    assert lane.label_conflicts(["never-used-01"], runs_root=tmp_path) == []


def test_a_step_that_never_returned_an_exit_code_is_not_a_verdict(monkeypatch, tmp_path):
    """A hung or unspawnable sample is infra, not a red row and not a green one."""
    lane = ctl()
    monkeypatch.setattr(lane.util, "run", lambda *a, **k: {
        "exitCode": None, "timedOut": True, "stdout": "", "stderr": ""})

    row = lane.green_row(GREEN_SPEC, "never-ran-01", runs_root=tmp_path)

    assert row["status"] == verify.INFRA
    assert row["met"] is False
    assert "timed out" in (row["infraInvalid"] or ""), row["infraInvalid"]


# --------------------------------------------------------- a run that really happened
def test_a_sample_that_really_ran_is_judged_exactly_as_before(monkeypatch):
    """Exit 0 with a cell this run wrote: every field and the verdict are unchanged."""
    lane = ctl()
    monkeypatch.setattr(lane, "run_sample", lambda *a, **k: {
        "result": {"exitCode": 0}, "cell": _cell(_passing_verifier()), "infra": None})

    row = lane.green_row(GREEN_SPEC, "a-label")

    assert row["status"] == verify.PASS and row["met"] is True
    assert (row["runnerExit"], row["verifierExit"], row["verdict"]) == (0, 0, "pass")
    assert row["elapsedSeconds"] == 1.605 and row["requestCount"] == 6
    assert row["pinsOk"] is True and row["infraInvalid"] is None
    assert row["staleCell"] is None
    assert row["expected"] == "verifier exits 0 with every battery passing"


def test_a_sample_that_really_failed_is_still_a_red_not_an_infra_failure(monkeypatch):
    """The fix must not launder a real red into an infrastructure excuse either."""
    lane = ctl()
    monkeypatch.setattr(lane, "run_sample", lambda *a, **k: {
        "result": {"exitCode": 1}, "cell": _cell(_failing_verifier()), "infra": None})

    row = lane.green_row(GREEN_SPEC, "a-label")

    assert row["status"] == verify.FAIL and row["met"] is False
    assert row["infraInvalid"] is None
    assert (row["runnerExit"], row["verifierExit"]) == (1, 1)

    caught = lane.red_row(MUTANT, SPECS, "a-label")
    assert caught["status"] == verify.PASS and caught["met"] is True
    assert caught["failedBatteries"] == MUTANT_BATTERIES
