"""A step-backed suite's declared size must be a number something compares.

`gate-fx4` declared `expected.cases = 72` while its three steps printed 15 + 13 + 3 + 60.
Nothing looked at the 72, so it survived every change to the matrix under it -- and a suite
that says "72 cases" while running 91 is a denominator nobody can use: the reader cannot
tell whether nine cases disappeared or the number was always decoration.

The rule now
------------
A step-backed suite states its size as `expected.cases`, and each step names the printed
counts that make it up (`counts`). `eval/runner.py` sums what the steps actually printed and
compares, and `eval/runner.py`/`eval/cli.py` refuse a declaration that names no counts at
all. Three properties are asserted here: the arithmetic of the shipped `gate-fx4`, the
refusal of a declaration nothing can check, and the red run that a short matrix earns.

`gate-fx3` is the fourth property, and the one that actually broke: its step declared
`greenCells`/`redCells`/`gateCells`, the lane printed the same three numbers as a nested
`green`/`red`/`gates` object, and the runner -- which can only read `"key": <int>` off the
pipe -- recorded all three as `null` and failed a step whose matrix had run perfectly
(`runs/repin-2026-11-21-after/gate-fx3/result.json`: `counted: 0` against 22 declared).
A suite and a lane agreeing about the numbers is not the same as them agreeing about the
*names*, so the names are asserted against the lane's own definition of them.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from eval import cli, core, pool, runner, verify

REPO = pool.REPO_ROOT

#: A step that prints `{"checks": 4, "failed": 0}` and takes about a fifth of a second, so
#: the counting rule is exercised by real subprocesses rather than by a mock.
STEP = "lanes/fx1/test_fixtures.py"


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _suite(tmp_path: Path, *, expected_cases, counts=("checks",)) -> tuple:
    """A one-step suite in `tmp_path`; returns (suite_id, manifest payload)."""
    step = {"id": "counting", "script": STEP, "args": []}
    if counts is not None:
        step["counts"] = list(counts)
    suite = {"suiteId": "planted-cases", "title": "a suite whose size is measurable",
             "level": "E1", "pinVersion": core.DIGEST_VERSION, "specGlobs": [],
             "expected": {"cases": expected_cases}, "steps": [step], "modes": ["selftest"]}
    suites = tmp_path / "suites"
    suites.mkdir(parents=True, exist_ok=True)
    (suites / "planted-cases.json").write_text(json.dumps(suite, indent=1), encoding="utf-8")
    manifest = {"manifestId": "planted", "suites": ["planted-cases"]}
    return suite, manifest


def _run(tmp_path: Path, expected_cases, counts=("checks",)) -> dict:
    suite, manifest = _suite(tmp_path, expected_cases=expected_cases, counts=counts)
    previous = os.environ.get("PET_EVAL_SUITES")
    os.environ["PET_EVAL_SUITES"] = str(tmp_path / "suites")
    try:
        return runner.run_suite("planted-cases", out_dir=tmp_path / "run",
                                manifest=manifest, mode="selftest", timeout=300)
    finally:
        if previous is None:
            os.environ.pop("PET_EVAL_SUITES", None)
        else:
            os.environ["PET_EVAL_SUITES"] = previous


# --------------------------------------------------------- the shipped declaration
#: `check_verifiers.py` runs every verifier against three ways of being unreadable
#: (missing summary, unparsable summary, no store) and each must come back exit 2. They are
#: cases the suite promises but does not state in `expect`, so the arithmetic names one here.
UNREADABLE_SHAPES = 3


def test_gate_fx4_declares_the_cases_its_steps_count():
    """The label and the arithmetic must be the same number, computed two ways."""
    suite = runner.load_suite("gate-fx4")
    steps = {step["id"]: step for step in suite["steps"]}

    assert suite["expected"]["cases"] == 91, (
        "gate-fx4's declared size is the sum of what its steps print")
    counted = [key for step in suite["steps"] for key in step.get("counts") or []]
    assert counted == ["redRejected", "greenAccepted", "unreadableCases", "checks"], (
        f"the steps must account for every case they produce, they declare {counted}")

    red = steps["verifiers"]["expect"]["redRejected"]
    green = steps["verifiers"]["expect"]["greenAccepted"]
    judge = steps["judge"]["expect"]["checks"]
    assert red + green + UNREADABLE_SHAPES + judge == suite["expected"]["cases"], (
        f"{red}+{green}+{UNREADABLE_SHAPES}+{judge} != {suite['expected']['cases']}")
    assert "15" in suite["casesNote"] and "60" in suite["casesNote"], (
        "the note must say where the number comes from: a bare 91 is a label again")


FX3_SELFTEST = REPO / "eval" / "lanes" / "fx3" / "selftest.py"

#: `fx3/selftest.py` adds two gate rows the plan does not hold: one spec planted with a
#: `blocked` reason (every sample in this lane is runnable now, so the refusal path plants
#: its own) and one spec with a pin flipped, so it can no longer describe itself. Both are
#: refusals `run_sample.py` must make before running anything.
PLANTED_GATES = 2

_LANE = None


def fx3_selftest():
    """The lane's own module, loaded by path: `fx3` ships no package."""
    global _LANE
    if _LANE is None:
        spec = importlib.util.spec_from_file_location("fx3_selftest_counts_under_test",
                                                      FX3_SELFTEST)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _LANE = module
    return _LANE


def test_gate_fx3_asks_for_the_counts_its_selftest_prints():
    """The names, and then the numbers read back the way the runner reads them.

    The counts come from the lane's inputs (`plan.json`'s runnable specs, `lib/mutants.py`,
    the planted blocked spec plus the flipped-pin gate) rather than from a recorded run: what is
    under test is the contract, not the samples, and a matrix that quietly shrank has to
    break the sum below rather than the expectation being adjusted to it.
    """
    lane = fx3_selftest()
    suite = runner.load_suite("gate-fx3")
    declared = [key for step in suite["steps"] for key in step.get("counts") or []]

    assert declared == list(lane.COUNT_KEYS), (
        f"gate-fx3 asks eval/runner.py for {declared}, the lane prints "
        f"{list(lane.COUNT_KEYS)}: a count the suite names and the lane does not print is "
        "recorded as null and fails a step that ran")

    plan = lane.fx3_plan.read(lane.PLAN)
    # Only `cells` is what `totals()` counts; the pass/fail detail beside it is the
    # matrix's business, which no static check can answer.
    summary = {
        "realProviderCalls": 0,
        "green": {"cells": len([item for item in plan["specs"] if not item.get("blocked")])},
        "red": {"cells": len(lane.mutants_module.MUTANTS)},
        "gates": {"cells": len([item for item in plan["specs"] if item.get("blocked")])
                  + PLANTED_GATES},
    }
    printed = json.dumps(lane.totals(summary), ensure_ascii=False)
    read = {key: runner._find_number(printed, key) for key in declared}
    assert read == {key: summary[group]["cells"] for key, group in lane.COUNT_KEYS.items()}, (
        "eval/runner.py cannot read the lane's printed totals: " + printed)

    assert sum(read.values()) == suite["expected"]["cases"], (
        f"{read} sums to {sum(read.values())}, gate-fx3 declares "
        f"expected.cases={suite['expected']['cases']}")


def test_every_step_backed_suite_that_declares_a_size_can_be_counted():
    """No suite may promise cases without naming the counts that add up to them."""
    for suite_id in core.read_json(pool.EVAL_ROOT / "suites" / "release45.json")["suites"]:
        suite = runner.load_suite(suite_id)
        if suite.get("adapter") or (suite.get("expected") or {}).get("cases") is None:
            continue
        declared = [(step["id"], step.get("counts")) for step in suite.get("steps") or []
                    if step.get("counts")]
        assert declared, (
            f"{suite_id} declares expected.cases="
            f"{suite['expected']['cases']} but no step says which printed counts make it up")


# ------------------------------------------------------------ the rule, exercised
def test_a_declaration_nobody_can_check_is_refused(tmp_path):
    suite, manifest = _suite(tmp_path, expected_cases=4, counts=None)
    os.environ["PET_EVAL_SUITES"] = str(tmp_path / "suites")
    try:
        with pytest.raises(runner.SuiteError) as error:
            runner.run_suite("planted-cases", out_dir=tmp_path / "run", manifest=manifest,
                             mode="selftest", timeout=300)
    finally:
        os.environ.pop("PET_EVAL_SUITES", None)
    assert "expected.cases" in str(error.value) and "counts" in str(error.value)


def test_a_declaration_nobody_can_check_is_reported_by_validate(tmp_path):
    _suite(tmp_path, expected_cases=4, counts=None)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"manifestId": "planted",
                                         "suites": ["planted-cases"]}), encoding="utf-8")
    previous = os.environ.get("PET_EVAL_SUITES")
    os.environ["PET_EVAL_SUITES"] = str(tmp_path / "suites")
    try:
        _manifest, problems = cli.validate_manifest(manifest_path)
    finally:
        if previous is None:
            os.environ.pop("PET_EVAL_SUITES", None)
        else:
            os.environ["PET_EVAL_SUITES"] = previous
    assert any("expected.cases" in problem for problem in problems), problems


def test_the_declared_size_is_compared_with_what_ran(tmp_path):
    """4 checks really run and 4 declared: green, and the numbers are on the record."""
    result = _run(tmp_path, expected_cases=4)
    assert result["exitCode"] == 0, json.dumps(result, ensure_ascii=False)[:1200]
    assert result["cases"] == {"declared": 4, "counted": 4, "byStep": {"counting": {"checks": 4}},
                               "ok": True}


def test_a_short_run_is_red_not_a_smaller_suite(tmp_path):
    """The declaration is 5, the step counted 4: that is a missing case, not a pass."""
    result = _run(tmp_path, expected_cases=5)
    assert result["exitCode"] == 1, (
        "a run that produced fewer cases than it declared must not exit 0: "
        + json.dumps(result["cases"], ensure_ascii=False))
    assert result["cases"]["ok"] is False
    assert result["cases"]["counted"] == 4 and result["cases"]["declared"] == 5
    assert "disagree" in result["cases"]["why"]


def test_a_count_that_stops_being_printed_is_a_failed_step(tmp_path):
    """The key a suite counts on is part of the contract: losing it is a red step."""
    suite, manifest = _suite(tmp_path, expected_cases=4, counts=("checks", "no-such-count"))
    os.environ["PET_EVAL_SUITES"] = str(tmp_path / "suites")
    try:
        result = runner.run_suite("planted-cases", out_dir=tmp_path / "run",
                                  manifest=manifest, mode="selftest", timeout=300)
    finally:
        os.environ.pop("PET_EVAL_SUITES", None)
    step = result["steps"][0]
    assert step["counts"] == {"checks": 4, "no-such-count": None}
    assert step["countMismatch"] == [{"key": "no-such-count", "actual": None}]
    assert step["status"] == verify.FAIL
    assert result["exitCode"] == 1
