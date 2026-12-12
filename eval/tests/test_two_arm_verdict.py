"""A two-arm comparison has to end in a verdict, not in a diff.

`verify.compare` used to answer "which cells differ". That answer cannot distinguish a real
improvement from a run that changed nothing, and it definitely cannot distinguish a regression
from a sample that is too small to mean anything. These tests are the three fixtures the audit
asks for — improvement, noise, regression — plus the two ways a verdict can be withheld:
too few judged runs, and a loss that only exists before the family is corrected.
"""
from __future__ import annotations

from eval import verify


def arm(scenario: str, passes: int, fails: int, prefix: str = "s") -> list[dict]:
    """One arm's cells for one scenario: `passes` passed samples and `fails` failed ones."""
    return [
        {"scenario": scenario, "sample": f"{prefix}-pass-{index}", "status": "pass"}
        for index in range(passes)
    ] + [
        {"scenario": scenario, "sample": f"{prefix}-fail-{index}", "status": "fail"}
        for index in range(fails)
    ]


def verdict_of(left: list[dict], right: list[dict], **kwargs) -> dict:
    return verify.two_arm(left, right, **kwargs)


def test_a_real_improvement_passes() -> None:
    result = verdict_of(arm("coding", 10, 10, "a"), arm("coding", 19, 1, "b"))
    assert result["verdict"] == verify.PASS, result
    # The baseline lost half of its samples and the candidate lost one in twenty: the
    # difference is not just "different", it is better.
    assert result["rates"]["all"]["loss"] < 0, result["rates"]["all"]


def test_noise_is_inconclusive_not_a_pass() -> None:
    """A loss past delta with no statistical support is exactly what "cannot tell" means."""
    result = verdict_of(arm("coding", 18, 2, "a"), arm("coding", 15, 5, "b"))
    assert result["verdict"] == verify.INCONCLUSIVE, result
    assert result["rates"]["all"]["loss"] > verify.DELTA, result["rates"]["all"]
    assert (
        verify.two_arm_exit(result["verdict"]) != 0
    ), "inconclusive must not exit 0: it is not evidence of improvement"


def test_a_regression_fails() -> None:
    result = verdict_of(arm("coding", 20, 0, "a"), arm("coding", 12, 8, "b"))
    assert result["verdict"] == verify.FAIL, result
    assert result["rates"]["all"]["loss"] > verify.DELTA, result["rates"]["all"]


def test_too_few_judged_runs_cannot_produce_a_verdict() -> None:
    result = verdict_of(arm("coding", 3, 2, "a"), arm("coding", 5, 0, "b"))
    assert result["verdict"] == verify.INCONCLUSIVE, result
    assert result["judged"]["left"] == 5 and result["judged"]["right"] == 5, result
    assert result["minJudged"] == verify.MIN_JUDGED, result
    assert any("judged" in reason for reason in result["reasons"]), result["reasons"]


def test_the_same_loss_fails_alone_and_is_inconclusive_in_a_family() -> None:
    """Holm correction, made visible.

    One scenario losing 2 → 6 out of 20 has p ≈ 0.070: under `alpha = 0.10` that is a
    regression on its own. Add a second scenario that changed nothing and the family grows to
    three tested rates, the threshold for the smallest p drops to 0.10/3 ≈ 0.033, and the same
    loss is no longer distinguishable from noise. Without the correction the gate would report
    a regression in a candidate that changed nothing — and a gate that cries wolf is a gate
    people turn off.
    """
    alone = verdict_of(arm("coding", 18, 2, "a"), arm("coding", 14, 6, "b"))
    assert alone["verdict"] == verify.FAIL, alone
    assert alone["familySize"] == 1, alone

    left = arm("coding", 18, 2, "a") + arm("search", 20, 0, "a")
    right = arm("coding", 14, 6, "b") + arm("search", 20, 0, "b")
    family = verdict_of(left, right)
    assert family["familySize"] == 3, family  # two scenarios plus the pooled rate
    assert family["verdict"] == verify.INCONCLUSIVE, family
    assert family["rates"]["coding"]["pValue"] == alone["rates"]["all"]["pValue"], family
    assert (
        "coding" in family["losses"]
    ), f"the loss is still recorded, it just does not clear the family: {family['losses']}"


def test_a_pass_requires_every_scenario_to_have_enough_runs() -> None:
    """Winning the easy half is not winning: the thin scenario withholds the verdict."""
    left = arm("coding", 19, 1, "a") + arm("hard", 1, 0, "a")
    right = arm("coding", 19, 1, "b") + arm("hard", 1, 0, "b")
    result = verdict_of(left, right)
    assert result["verdict"] == verify.INCONCLUSIVE, result
    assert any("hard" in reason for reason in result["reasons"]), result["reasons"]


def test_unjudged_cells_are_counted_and_never_become_passes() -> None:
    left = arm("coding", 18, 2, "a") + [
        {"scenario": "coding", "sample": "a-skip-0", "status": "skipped"},
        {"scenario": "coding", "sample": "a-stale-0", "status": "stale"},
    ]
    right = arm("coding", 18, 2, "b")
    result = verdict_of(left, right)
    assert result["unjudged"]["left"] == 2, result
    assert result["verdict"] == verify.PASS, result


def test_the_gate_exit_code_is_the_verdict() -> None:
    assert verify.two_arm_exit(verify.PASS) == 0
    assert verify.two_arm_exit(verify.FAIL) == 1
    assert verify.two_arm_exit(verify.INCONCLUSIVE) == 1
