"""Verdicts, and the denominators that are not allowed to shrink.

The rule this module exists to enforce comes from the production standard §8.2(5): a
failed sample, a timeout, a budget stop, a stale pin and a cell nobody judged all stay in
the denominator. The tempting arithmetic -- report `passed / (passed + failed)` and watch
the rate climb as soon as the hard samples go stale -- is exactly what makes a gate
useless, so it is not available here: `success_rate` divides by *planned*.

Cell statuses, and what each means for the gate:
    pass             every criterion held
    fail             a criterion did not hold
    stale            a pinned fingerprint moved, so nothing was graded
    skipped          declared but not executed in this run
    infraInvalid     the harness, the server or the fixture generation broke
    unexecuted       planned, no verdict at all
Only `pass` counts as a pass, and a suite exits 0 only when every planned cell passed.
"""
from __future__ import annotations

from fractions import Fraction
from math import comb

PASS = "pass"
FAIL = "fail"
STALE = "stale"
SKIPPED = "skipped"
INFRA = "infraInvalid"
UNEXECUTED = "unexecuted"

#: Every status a cell may carry. Anything else is a runner bug, not a verdict.
STATUSES = (PASS, FAIL, STALE, SKIPPED, INFRA, UNEXECUTED)

#: Statuses that mean "we do not know whether this works". They are counted, not dropped.
UNJUDGED = (STALE, SKIPPED, INFRA, UNEXECUTED)

#: Third verdict for a two-arm comparison: the runs cannot tell the two arms apart.
INCONCLUSIVE = "inconclusive"

#: The most a candidate may lose on any rate before the loss counts at all. Below it the
#: difference is noise nobody should re-tune a build over.
DELTA = 0.05

#: The least number of judged runs one arm must have, per scenario, before `pass` is possible.
#: A rate computed from three samples is not a rate, and "we ran the easy half and won" is the
#: shape this floor exists to stop.
MIN_JUDGED = 20

#: Family-wise error rate for the Holm-corrected one-sided test.
ALPHA = 0.10


def normalize_status(value) -> str:
    """Map whatever a lane wrote into one of `STATUSES`; unknown is never a pass."""
    if value is None:
        return UNEXECUTED
    text = str(value).strip()
    if text in STATUSES:
        return text
    lowered = text.lower()
    aliases = {
        "ok": PASS, "passed": PASS, "green": PASS,
        "error": FAIL, "failed": FAIL, "red": FAIL,
        "blocked": SKIPPED, "todo": SKIPPED, "not-run": UNEXECUTED,
        "infra_invalid": INFRA, "infrastructure_invalid": INFRA,
        "cancelled": INFRA, "timeout": INFRA,
    }
    return aliases.get(lowered, FAIL)


def summarize(cells, *, planned: int | None = None) -> dict:
    """Counts, denominators and the exit rule for one run.

    `planned` defaults to the number of cells seen, but a suite that declares its expected
    size passes it in: a run that produced 44 of 67 planned cells must not look like a
    44-cell suite that went green.
    """
    counts = {status: 0 for status in STATUSES}
    for cell in cells:
        counts[normalize_status(cell.get("status"))] += 1
    seen = len(list(cells))
    planned = seen if planned is None else int(planned)
    judged = counts[PASS] + counts[FAIL]
    total = max(planned, seen)
    return {
        "planned": total,
        "produced": seen,
        "executed": judged,
        "passed": counts[PASS],
        "failed": counts[FAIL],
        "stale": counts[STALE],
        "skipped": counts[SKIPPED],
        "infraInvalid": counts[INFRA],
        "unexecuted": counts[UNEXECUTED] + max(0, total - seen),
        "missing": max(0, total - seen),
        # The denominator is *planned*, never "the ones that ran".
        "successRate": (counts[PASS] / total) if total else 0.0,
        "judgedRate": (judged / total) if total else 0.0,
    }


def exit_code(summary: dict) -> int:
    """0 only when every planned cell was executed and passed."""
    if not summary.get("planned"):
        return 1  # a suite with no planned samples is a broken manifest, not a green gate
    if summary["missing"] or summary["unexecuted"] or summary["skipped"]:
        return 1
    if summary["stale"] or summary["infraInvalid"] or summary["failed"]:
        return 1
    return 0 if summary["passed"] == summary["planned"] else 1


def verdict_matrix(cells) -> dict:
    """`{cell_id: status}` — the thing two runs are compared on."""
    matrix = {}
    for cell in cells:
        cell_id = cell.get("cellId") or cell.get("cell") or _fallback_id(cell)
        matrix[cell_id] = normalize_status(cell.get("status"))
    return matrix


def _fallback_id(cell) -> str:
    scenario = cell.get("scenario") or ""
    sample = cell.get("sample") or ""
    attempt = cell.get("attempt") or "attempt-1"
    if not scenario and not sample:
        raise ValueError(f"cell has no id: {sorted(cell)}")
    return f"{scenario}/{sample}@{attempt}"


def compare(left, right, *, left_name="left", right_name="right") -> dict:
    """Verdict-level diff of two runs, over the union of their cells.

    A cell present on one side only is a difference, not a match: that is the shape of
    "the run that skipped the hard sample looked identical".
    """
    left_matrix = verdict_matrix(left) if not isinstance(left, dict) else left
    right_matrix = verdict_matrix(right) if not isinstance(right, dict) else right
    ids = sorted(set(left_matrix) | set(right_matrix))
    rows = []
    for cell_id in ids:
        before = left_matrix.get(cell_id)
        after = right_matrix.get(cell_id)
        if before == after:
            continue
        rows.append({"cellId": cell_id, left_name: before, right_name: after})
    return {
        "cells": len(ids),
        "identical": not rows,
        "differing": len(rows),
        "differences": rows,
    }

# ---------------------------------------------------------------------------
# two arms: is the candidate worse, and can the runs tell?
# ---------------------------------------------------------------------------


def _judged_by_scenario(cells) -> dict:
    """`{scenario: {"passes", "fails", "unjudged"}}` — unjudged cells counted, never passes."""
    stats = {}
    for cell in cells:
        scenario = cell.get("scenario")
        if not scenario:
            scenario = _fallback_id(cell).split("/")[0] or "(all)"
        row = stats.setdefault(scenario, {"passes": 0, "fails": 0, "unjudged": 0})
        status = normalize_status(cell.get("status"))
        if status == PASS:
            row["passes"] += 1
        elif status == FAIL:
            row["fails"] += 1
        else:
            row["unjudged"] += 1
    return stats


def _hypergeom_pmf(k: int, draws: int, marked: int, total: int) -> Fraction:
    """P(exactly `k`) for a hypergeometric draw, exact rather than floating point."""
    if k < 0 or k > draws or marked - k < 0 or total - marked - (draws - k) < 0:
        return Fraction(0)
    return Fraction(comb(marked, k) * comb(total - marked, draws - k), comb(total, draws))


def mid_p_more(
    candidate_failures: int, candidate_n: int, total_failures: int, total_n: int
) -> float:
    """One-sided mid-p for "the candidate fails more than the pooled rate explains".

    The statistic is the candidate arm's failure count under the null that both arms share one
    failure rate: `X ~ Hypergeom(total_n, total_failures, candidate_n)`. The mid-p subtracts
    half the probability of the observed value, which is the usual correction for a discrete
    test that would otherwise be conservative enough to hide a real regression.
    """
    observed = _hypergeom_pmf(candidate_failures, candidate_n, total_failures, total_n)
    tail = sum(
        (
            _hypergeom_pmf(k, candidate_n, total_failures, total_n)
            for k in range(candidate_failures, min(candidate_n, total_failures) + 1)
        ),
        Fraction(0),
    )
    return float(tail - observed / 2)


def _holm(pvalues: dict, alpha: float) -> list:
    """Holm step-down: the rates whose loss survives the family correction."""
    ordered = sorted(pvalues.items(), key=lambda item: item[1])
    rejected = []
    family = len(ordered)
    for index, (name, p) in enumerate(ordered):
        if p <= alpha / (family - index):
            rejected.append(name)
        else:
            break
    return rejected


def _rate_row(left: dict, right: dict, left_name: str, right_name: str) -> dict:
    """One rate: both arms, the candidate's loss, and the one-sided test behind it."""
    loss = None
    p_value = None
    if left["judged"] and right["judged"]:
        loss = right["failureRate"] - left["failureRate"]
        p_value = mid_p_more(
            right["fails"],
            right["judged"],
            left["fails"] + right["fails"],
            left["judged"] + right["judged"],
        )
    return {left_name: left, right_name: right, "loss": loss, "pValue": p_value}


def _counts(stats: dict, scenario: str) -> dict:
    row = stats.get(scenario, {"passes": 0, "fails": 0, "unjudged": 0})
    judged = row["passes"] + row["fails"]
    return {
        "passes": row["passes"],
        "fails": row["fails"],
        "judged": judged,
        "unjudged": row["unjudged"],
        "failureRate": (row["fails"] / judged) if judged else None,
    }


def _pooled(stats: dict) -> dict:
    passes = sum(row["passes"] for row in stats.values())
    fails = sum(row["fails"] for row in stats.values())
    judged = passes + fails
    return {
        "passes": passes,
        "fails": fails,
        "judged": judged,
        "unjudged": sum(row["unjudged"] for row in stats.values()),
        "failureRate": (fails / judged) if judged else None,
    }


def two_arm(
    left,
    right,
    *,
    left_name: str = "current",
    right_name: str = "candidate",
    delta: float = DELTA,
    min_judged: int = MIN_JUDGED,
    alpha: float = ALPHA,
) -> dict:
    """The verdict on a second arm: `pass` / `fail` / `inconclusive`.

    The three answers mean exactly what they say, and only one of them is good news:

    * `pass` — no rate lost more than `delta`, and every scenario had `min_judged` judged runs
      in **both** arms;
    * `fail` — some rate lost more than `delta` and a Holm-corrected one-sided test rejected
      "no loss" for it;
    * `inconclusive` — everything else, including a loss past `delta` that the sample cannot
      separate from noise. It is not a pass, and the caller must not treat it as one.

    The cell lists are the same ones `compare` takes, so the diff and the verdict can never be
    computed from two different ideas of what a run contains.
    """
    left_stats = _judged_by_scenario(left)
    right_stats = _judged_by_scenario(right)
    scenarios = sorted(set(left_stats) | set(right_stats))
    reasons = []

    rates = {}
    for scenario in scenarios:
        rates[scenario] = _rate_row(
            _counts(left_stats, scenario), _counts(right_stats, scenario), left_name, right_name
        )
    pooled_left = _pooled(left_stats)
    pooled_right = _pooled(right_stats)
    rates["all"] = _rate_row(pooled_left, pooled_right, left_name, right_name)

    # The family is every rate that was tested. The pooled rate is the same data as the single
    # scenario it pools, so counting both would correct twice for one hypothesis.
    family = [name for name in rates if name != "all" or len(scenarios) > 1]
    for name, row in rates.items():
        row["inFamily"] = name in family

    verdict = PASS
    if pooled_left["judged"] < min_judged or pooled_right["judged"] < min_judged:
        verdict = INCONCLUSIVE
        reasons.append(
            f"fewer than {min_judged} judged run(s) in an arm "
            f"({left_name}: {pooled_left['judged']}, {right_name}: {pooled_right['judged']}); "
            "a rate from these numbers is not a rate"
        )
    thin = [
        name
        for name in scenarios
        if _counts(left_stats, name)["judged"] < min_judged
        or _counts(right_stats, name)["judged"] < min_judged
    ]
    if thin:
        verdict = INCONCLUSIVE
        reasons.append(
            f"scenario(s) with fewer than {min_judged} judged run(s) in an arm: " + ", ".join(thin)
        )

    losses = {
        name: row["pValue"]
        for name, row in rates.items()
        if row["inFamily"] and row["loss"] is not None and row["loss"] > delta
    }
    if losses:
        rejected = _holm(losses, alpha)
        if rejected:
            verdict = FAIL
            for name in rejected:
                reasons.append(
                    f"{name}: loss {rates[name]['loss']:.3f} > delta {delta} and the "
                    f"Holm-corrected test rejected 'no loss' (p={rates[name]['pValue']:.4f})"
                )
        elif verdict != INCONCLUSIVE:
            verdict = INCONCLUSIVE
            for name in sorted(losses):
                reasons.append(
                    f"{name}: loss {rates[name]['loss']:.3f} > delta {delta}, but the sample "
                    f"cannot separate it from noise (p={rates[name]['pValue']:.4f} against a "
                    f"family of {len(family)})"
                )
    if verdict == PASS:
        worst = max((row["loss"] for row in rates.values() if row["loss"] is not None), default=0.0)
        reasons.append(
            f"no rate lost more than delta {delta} (largest change {worst:+.3f}) and every "
            f"scenario had at least {min_judged} judged run(s) in both arms"
        )

    return {
        "verdict": verdict,
        "delta": delta,
        "minJudged": min_judged,
        "alpha": alpha,
        "familySize": len(family),
        "family": family,
        "scenarios": scenarios,
        "judged": {"left": pooled_left["judged"], "right": pooled_right["judged"]},
        "unjudged": {"left": pooled_left["unjudged"], "right": pooled_right["unjudged"]},
        "losses": sorted(losses),
        "rates": rates,
        "reasons": reasons,
    }


def two_arm_exit(verdict: str) -> int:
    """The gate's exit code: only `pass` is 0.

    `inconclusive` deliberately exits non-zero. A comparison nobody could decide is not
    evidence that the batch improved, and a green exit would be read as exactly that.
    """
    return 0 if verdict == PASS else 1
