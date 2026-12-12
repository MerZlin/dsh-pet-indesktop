"""`eval.reliability`: the two numbers, the denominators, and the gate's refusals.

The tests are written against the rules in the module's own docstring, because those are
the rules a gate either has or does not: what counts in `n`, what counts in `c`, what a
missing measurement does, and which inputs are `exit 2` rather than a pass.
"""
from __future__ import annotations

import json

import pytest

from eval import reliability as R
from eval import verify


# ---------------------------------------------------------------------------
# The two numbers
# ---------------------------------------------------------------------------
def test_pass_pow_k_is_the_chance_every_run_passes():
    # 3 of 5 passed, asking about 3 consecutive runs: exactly one of the C(5,3)=10 triples
    # is all-pass.
    assert R.pass_pow_k(5, 3, 3) == pytest.approx(0.1)
    # 3 of 3 passed: the only triple is the one that happened.
    assert R.pass_pow_k(3, 3, 3) == pytest.approx(1.0)
    # 2 of 5: no triple can be all-pass.
    assert R.pass_pow_k(5, 2, 3) == 0.0


def test_pass_at_k_is_the_chance_at_least_one_run_passes():
    assert R.pass_at_k(5, 3, 3) == pytest.approx(1.0)
    # 1 of 5 passed: C(4,3)/C(5,3) = 4/10 triples hold only failures, so 0.6.
    assert R.pass_at_k(5, 1, 3) == pytest.approx(0.6)
    assert R.pass_at_k(5, 0, 3) == 0.0


def test_the_two_numbers_diverge_far_enough_that_quoting_the_wrong_one_is_visible():
    """`Pass@k` grows with attention and `Pass^k` falls with it. A gate that reads the
    first as stability gets easier the longer it watches, which is the confusion the
    guide's row 17 names."""
    n, c = 10, 9
    assert R.pass_at_k(n, c, 5) == pytest.approx(1.0)
    assert R.pass_pow_k(n, c, 5) == pytest.approx(0.5)


def test_a_chain_with_fewer_judged_runs_than_k_states_nothing_rather_than_zero():
    """A zero would read as "it always fails"; the truth is "there is not enough
    evidence", and the gate has to fail for the second reason too — but saying which
    matters to the person reading it."""
    document = {"repeats": 1, "runs": [{"chainId": "c1", "repeat": 0, "outcome": "passed"}]}
    report = R.summarize(document, 3)
    row = report["chains"][0]
    assert row["passPowK"] is None
    assert "fewer than k=3" in row["insufficient"]
    assert report["totals"]["chainsInsufficient"] == 1
    assert report["totals"]["passPowK"] is None


# ---------------------------------------------------------------------------
# The denominators
# ---------------------------------------------------------------------------
def test_every_judged_run_counts_in_order_and_no_retry_is_dropped():
    document = {
        "repeats": 3,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "failed"},
            {"chainId": "c1", "repeat": 1, "outcome": "passed"},
            {"chainId": "c1", "repeat": 2, "outcome": "passed"},
        ],
    }
    report = R.summarize(document, 3)
    assert report["chains"][0]["judgedRuns"] == 3
    assert report["chains"][0]["completed"] == 2
    assert report["chains"][0]["passPowK"] == 0.0


def test_order_comes_from_the_repeat_number_not_the_list_position():
    """A result re-read after being sorted must state the same thing: "all k consecutive
    runs passed" is about the runs' own order."""
    document = {
        "repeats": 2,
        "runs": [
            {"chainId": "c1", "repeat": 1, "outcome": "passed"},
            {"chainId": "c1", "repeat": 0, "outcome": "passed"},
        ],
    }
    report = R.summarize(document, 2)
    assert report["chains"][0]["passPowK"] == 1.0


def test_exhausted_counts_against_pass_pow_k_but_is_reported_on_its_own():
    """Running out of budget is not "answered wrong", but the task was not completed. One
    total must not hide which of the two it was."""
    document = {
        "repeats": 2,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "exhausted"},
            {"chainId": "c1", "repeat": 1, "outcome": "passed"},
        ],
    }
    report = R.summarize(document, 2)
    row = report["chains"][0]
    assert row["completed"] == 1 and row["exhausted"] == 1 and row["failed"] == 0
    assert row["passPowK"] == 0.0
    assert report["totals"]["exhaustedRuns"] == 1
    assert report["totals"]["failedRuns"] == 0


def test_infrastructure_runs_are_excluded_from_the_verdict_and_counted_visibly():
    document = {
        "repeats": 3,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "passed"},
            {"chainId": "c1", "repeat": 1, "outcome": "passed"},
            {"chainId": "c1", "repeat": 2, "outcome": "infra"},
        ],
    }
    report = R.summarize(document, 2)
    row = report["chains"][0]
    assert row["judgedRuns"] == 2 and row["infraRuns"] == 1
    assert row["passPowK"] == 1.0
    assert row["infraShare"] == pytest.approx(1 / 3, rel=1e-6)


def test_an_outcome_this_build_does_not_know_is_not_a_pass():
    document = {
        "repeats": 2,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "passed"},
            {"chainId": "c1", "repeat": 1, "outcome": "brand_new_status"},
        ],
    }
    report = R.summarize(document, 2)
    row = report["chains"][0]
    assert row["unknownOutcomes"] == ["brand_new_status"]
    assert row["judgedRuns"] == 1, "an unknown outcome never enters the judged count"


def test_the_outcome_spellings_agree_with_the_verifier_and_the_paired_module():
    """This module repeats the spellings rather than importing them so it can be read on
    its own; that freedom is only safe while the strings still match."""
    from eval import paired

    assert R.OUTCOME_PASSED == paired.PASSED
    assert R.OUTCOME_FAILED == paired.FAILED
    assert R.OUTCOME_EXHAUSTED == paired.EXHAUSTED
    assert R.OUTCOME_INFRA == paired.INFRA
    assert R.OUTCOME_UNJUDGED == paired.UNJUDGED
    assert verify.PASS == "pass"  # the verifier's own word, for the record


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------
def _document(passes: int, runs: int, chains: int = 1) -> dict:
    records = []
    for chain in range(chains):
        for repeat in range(runs):
            records.append(
                {
                    "chainId": f"chain{chain}",
                    "repeat": repeat,
                    "outcome": "passed" if repeat < passes else "failed",
                    "seconds": 10.0,
                    "cost": {"amount": 0.5},
                }
            )
    return {"repeats": runs, "runs": records}


def test_a_declared_floor_that_is_met_holds():
    report, found = R.gate(_document(3, 3), 3, R.Thresholds(min_pass_pow_k=0.9))
    assert found == []
    assert report["verdict"] == "held"


def test_a_floor_that_is_missed_fails_and_says_which_number_missed():
    report, found = R.gate(_document(2, 3), 3, R.Thresholds(min_pass_pow_k=0.9))
    assert report["verdict"] == "did_not_hold"
    assert len(found) == 1 and "pass^3" in found[0] and "below" in found[0]


def test_a_gate_with_no_declared_threshold_refuses_to_run():
    """"It passed" with an implied number is this module deciding what reliable enough
    means."""
    with pytest.raises(R.ReliabilityError):
        R.gate(_document(3, 3), 3, R.Thresholds())


def test_a_missing_guardrail_reading_is_a_failure_not_a_skip():
    document = {
        "repeats": 3,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "passed"},
            {"chainId": "c1", "repeat": 1, "outcome": "passed"},
            {"chainId": "c1", "repeat": 2, "outcome": "passed"},
        ],
    }
    _report, found = R.gate(document, 3, R.Thresholds(max_p95_seconds=30.0))
    assert any("no reading" in line for line in found), found


def test_a_chain_whose_runs_were_mostly_broken_fails_on_the_infra_ceiling():
    document = {
        "repeats": 3,
        "runs": [
            {"chainId": "c1", "repeat": 0, "outcome": "passed"},
            {"chainId": "c1", "repeat": 1, "outcome": "infra"},
            {"chainId": "c1", "repeat": 2, "outcome": "infra"},
        ],
    }
    report, found = R.gate(
        document, 1, R.Thresholds(min_pass_pow_k=0.5, max_infra_share=0.10)
    )
    assert report["verdict"] == "did_not_hold"
    assert any("infrastructure" in line for line in found), found


def test_an_insufficient_chain_fails_the_gate_even_when_the_floor_is_zero():
    document = {"repeats": 1, "runs": [{"chainId": "c1", "repeat": 0, "outcome": "passed"}]}
    _report, found = R.gate(document, 3, R.Thresholds(min_pass_pow_k=0.0))
    assert any("fewer than k=3" in line for line in found), found


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------
def test_the_command_exits_zero_on_a_held_result(tmp_path):
    result = tmp_path / "paired-result.json"
    result.write_text(json.dumps(_document(3, 3)), encoding="utf-8")
    assert R.main(["--result", str(result), "--k", "3", "--min-pass-k", "0.9"]) == 0


def test_the_command_exits_one_on_a_breach(tmp_path):
    result = tmp_path / "paired-result.json"
    result.write_text(json.dumps(_document(1, 3)), encoding="utf-8")
    assert R.main(["--result", str(result), "--k", "3", "--min-pass-k", "0.9"]) == 1


def test_the_command_exits_two_when_it_cannot_judge(tmp_path):
    result = tmp_path / "paired-result.json"
    result.write_text(json.dumps(_document(3, 3)), encoding="utf-8")
    # No threshold declared: the run could not be judged as asked.
    assert R.main(["--result", str(result), "--k", "3"]) == 2
    # Not JSON at all: the same class of answer, never a silent pass.
    broken = tmp_path / "broken.json"
    broken.write_text("not json", encoding="utf-8")
    assert R.main(["--result", str(broken), "--k", "3", "--min-pass-k", "0.5"]) == 2
    # A result with no runs: nothing to judge.
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"repeats": 3}), encoding="utf-8")
    assert R.main(["--result", str(empty), "--k", "3", "--min-pass-k", "0.5"]) == 2
