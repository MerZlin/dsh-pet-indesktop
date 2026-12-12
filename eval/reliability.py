"""Consecutive reliability, and the gate that decides it.

`eval compare` answers "did this cell move between two builds". `eval paired` answers "are
these two systems in the same league, judged by one verifier on the same tasks". Neither
answers the question a production gate has to answer, and the guide names the confusion
exactly (`AI-AGENT-BOOK-GENERAL-HARNESS-AND-CODING-AGENT-GUIDE.md` §7, row 17):

    **单次 Green 宣称稳定**：测试一次通过即认为稳定。替代：按明确的重复口径报告 `Pass^k`
    连续可靠性 … 验：CI 对未达可靠性阈值或护栏越界返回非零退出码。

Two numbers, two questions:

* **Pass@k** — "can it ever do this". The unbiased estimator over `n` judged runs of which
  `c` passed, `1 - C(n-c, k) / C(n, k)`: the chance that **at least one** of `k` runs passes.
  This is a capability exploration number. It goes up as `n` grows even when the system does
  not improve, and a gate that reads it as stability is a gate that gets easier the longer
  you watch.
* **Pass^k** — "does it do this every time". `C(c, k) / C(n, k)`: the chance that **all** of
  `k` consecutive runs pass. It is bounded by the single-run pass rate and it **falls** as
  `k` grows. That is the number a user experiences, so that is the number the gate reads.

What this module refuses, in the same spirit as `paired.py`:

* **It does not drop a retry from the denominator.** Every judged run counts, in the order
  it happened. A task whose third repeat failed is a task that failed.
* **It does not merge `exhausted` into `failed`.** "Ran out of budget" and "answered wrong"
  are different findings. Both count against Pass^k (the task was not completed) and both
  are reported separately, so one total never hides which one is the actual problem.
* **It does not silently skip a chain with too few runs.** `k` larger than the judged runs
  a chain has is `insufficient`, which **fails** the gate. Dropping it would make the gate
  pass by having less evidence.
* **It does not count `infra` as a verdict about the system.** A run whose isolation
  evidence broke is not evidence either way (`paired.py` says the same and calls it `infra`).
  Those runs are excluded from `n` and reported with their count; a chain whose infra share
  exceeds the declared ceiling fails the gate, because "we could not measure" is not "it
  passed".
* **It does not invent a threshold.** A gate with no declared number is `exit 2`: the run
  could not be judged, and a default would be this module deciding what "reliable enough"
  means.

Shapes: the input is a `paired-result.json` (the document `paired.run_paired` writes) or any
JSON object with a `runs` list of records carrying `chainId`, `repeat`, `outcome` and
optionally `seconds` / `cost.amount`. `chainId` is the task; `repeat` orders the runs.

    python -m eval.reliability --result <paired-result.json> --k 3 \
        --min-pass-k 0.80 --max-error-rate 0.25 --max-infra-share 0.10

Exit codes, the same three `eval` already uses: `0` held, `1` did not hold, `2` could not be
judged as asked (missing `k`, missing thresholds, unreadable input).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

#: The outcome spellings `paired.py` writes. Repeated here rather than imported so this
#: module can be read on its own; `test_reliability.py` pins the two to each other.
OUTCOME_PASSED = "passed"
OUTCOME_FAILED = "failed"
OUTCOME_EXHAUSTED = "exhausted"
OUTCOME_INFRA = "infra"
OUTCOME_UNJUDGED = "unjudged"

#: Outcomes that are a verdict about the system: they count in `n`.
JUDGED = (OUTCOME_PASSED, OUTCOME_FAILED, OUTCOME_EXHAUSTED)
#: Outcomes that count as "the task was completed" for `c`.
COMPLETED = (OUTCOME_PASSED,)


class ReliabilityError(ValueError):
    """The result could not be judged as asked. Always `exit 2`, never a silent `0`."""


@dataclass
class ChainReliability:
    """One task's runs, in the order they happened."""

    chain_id: str
    #: Judged outcomes, oldest repeat first. `infra`/`unjudged` are not here.
    judged: list[str] = field(default_factory=list)
    #: Runs thrown out as infrastructure failures, counted so they are visible.
    infra: int = 0
    #: Runs whose outcome this build does not recognise. Reported, never guessed into a
    #: verdict: an unknown outcome is not a pass.
    unknown: list[str] = field(default_factory=list)
    #: Per-run wall clock and cost, when the result carries them. Used by the guardrails.
    seconds: list[float] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    #: How many repeats the manifest planned for this chain, when it says.
    planned_repeats: int | None = None

    @property
    def n(self) -> int:
        return len(self.judged)

    @property
    def c(self) -> int:
        return sum(1 for outcome in self.judged if outcome in COMPLETED)

    @property
    def exhausted(self) -> int:
        return sum(1 for outcome in self.judged if outcome == OUTCOME_EXHAUSTED)

    @property
    def failed(self) -> int:
        return sum(1 for outcome in self.judged if outcome == OUTCOME_FAILED)

    @property
    def infra_share(self) -> float:
        attempted = self.n + self.infra
        return 0.0 if attempted == 0 else self.infra / attempted

    def insufficient(self, k: int) -> str | None:
        """Why this chain cannot state Pass^k, or `None` when it can."""
        if self.n < k:
            return (
                f"{self.chain_id}: {self.n} judged run(s), fewer than k={k}; a chain with "
                f"less evidence than the repeated-run claim needs cannot state it"
            )
        return None


def pass_at_k(n: int, c: int, k: int) -> float:
    """`1 - C(n-c, k) / C(n, k)` — the chance at least one of `k` runs passes.

    Unbiased for `n` i.i.d. runs of which `c` passed, which is the estimator the guide's
    `Pass@k` means. `n < k` or `c == 0` makes it `0.0` rather than an exception: "no run
    passed" is a real, reportable answer.
    """
    if n <= 0 or k <= 0 or c <= 0 or n < k:
        return 0.0
    c = min(c, n)
    failures = n - c
    if failures < k:
        return 1.0
    return 1.0 - (math.comb(failures, k) / math.comb(n, k))


def pass_pow_k(n: int, c: int, k: int) -> float:
    """`C(c, k) / C(n, k)` — the chance that **all** of `k` runs pass."""
    if n <= 0 or k <= 0 or n < k or c < k:
        return 0.0
    c = min(c, n)
    return math.comb(c, k) / math.comb(n, k)


def _guard_float(record: Mapping[str, Any], *path: str) -> float | None:
    value: Any = record
    for key in path:
        if not isinstance(value, Mapping) or key not in value:
            return None
        value = value[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def chains_from_result(document: Mapping[str, Any]) -> list[ChainReliability]:
    """Reads the per-task runs out of a `paired-result.json`, in repeat order."""
    runs = document.get("runs")
    if not isinstance(runs, list):
        raise ReliabilityError("the result has no `runs` list, so there is nothing to judge")
    planned = document.get("repeats")
    by_chain: dict[str, list[Mapping[str, Any]]] = {}
    for position, record in enumerate(runs):
        if not isinstance(record, Mapping):
            raise ReliabilityError(f"a run record is not an object: {record!r}")
        chain_id = record.get("chainId")
        if not isinstance(chain_id, str) or not chain_id:
            raise ReliabilityError(f"a run record has no chainId: {record!r}")
        by_chain.setdefault(chain_id, []).append(record)

    out: list[ChainReliability] = []
    for chain_id in sorted(by_chain):
        records = by_chain[chain_id]
        # `repeat` is the run's own order when the result states it; the position in the
        # list is the fallback, because "the order they arrived in" is still an order and
        # inventing one would be worse than using the one at hand.
        ordered = sorted(
            enumerate(records),
            key=lambda pair: (
                pair[1].get("repeat") if isinstance(pair[1].get("repeat"), int) else pair[0]
            ),
        )
        chain = ChainReliability(
            chain_id=chain_id,
            planned_repeats=planned if isinstance(planned, int) else None,
        )
        for _, record in ordered:
            outcome = record.get("outcome")
            if outcome in JUDGED:
                chain.judged.append(str(outcome))
            elif outcome in (OUTCOME_INFRA, OUTCOME_UNJUDGED):
                # `unjudged` is a verdict on the *handling* of a run, not on the system:
                # "the verifier was stale" says nothing about whether the task would be
                # done. It is counted with the infrastructural losses for the same reason.
                chain.infra += 1
            else:
                chain.unknown.append(str(outcome))
            seconds = _guard_float(record, "seconds")
            if seconds is not None:
                chain.seconds.append(seconds)
            cost = _guard_float(record, "cost", "amount")
            if cost is not None:
                chain.costs.append(cost)
        out.append(chain)
    return out


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def summarize(document: Mapping[str, Any], k: int) -> dict:
    """Per-task and aggregate `Pass@k` / `Pass^k`, plus the guardrail readings."""
    if k <= 0:
        raise ReliabilityError(f"k must be a positive whole number of repeats, got {k}")
    chains = chains_from_result(document)
    if not chains:
        raise ReliabilityError("the result holds no runs, so no reliability can be stated")
    rows = []
    for chain in chains:
        reason = chain.insufficient(k)
        rows.append(
            {
                "chainId": chain.chain_id,
                "judgedRuns": chain.n,
                "completed": chain.c,
                "failed": chain.failed,
                "exhausted": chain.exhausted,
                "infraRuns": chain.infra,
                "infraShare": round(chain.infra_share, 6),
                "unknownOutcomes": chain.unknown,
                "passAtK": None if reason else round(pass_at_k(chain.n, chain.c, k), 6),
                "passPowK": None if reason else round(pass_pow_k(chain.n, chain.c, k), 6),
                "insufficient": reason,
            }
        )
    judged = [row for row in rows if row["passPowK"] is not None]
    seconds = [value for chain in chains for value in chain.seconds]
    costs = [value for chain in chains for value in chain.costs]
    totals = {
        "chains": len(rows),
        "chainsJudged": len(judged),
        "chainsInsufficient": len(rows) - len(judged),
        "judgedRuns": sum(row["judgedRuns"] for row in rows),
        "completedRuns": sum(row["completed"] for row in rows),
        "failedRuns": sum(row["failed"] for row in rows),
        "exhaustedRuns": sum(row["exhausted"] for row in rows),
        "infraRuns": sum(row["infraRuns"] for row in rows),
        # The two aggregates answer different questions and are never merged:
        #  * `passPowK` — the mean over tasks of "all k runs of this task passed";
        #  * `tasksAllPassed` — how many tasks cleared that bar at all.
        "passPowK": (
            None
            if not judged
            else round(sum(row["passPowK"] for row in judged) / len(judged), 6)
        ),
        "passAtK": (
            None
            if not judged
            else round(sum(row["passAtK"] for row in judged) / len(judged), 6)
        ),
        "tasksAllPassed": sum(1 for row in judged if row["passPowK"] == 1.0),
        "errorRate": None,
        "p95Seconds": None if not seconds else round(_percentile(seconds, 0.95), 3),
        "meanCost": None if not costs else round(sum(costs) / len(costs), 6),
    }
    attempted = totals["judgedRuns"] + totals["infraRuns"]
    if attempted:
        not_completed = totals["failedRuns"] + totals["exhaustedRuns"]
        totals["errorRate"] = round(not_completed / totals["judgedRuns"], 6) if totals[
            "judgedRuns"] else None
    return {
        "k": k,
        "repeatsPlanned": document.get("repeats"),
        "chains": rows,
        "totals": totals,
        # The sentence a table quoted out of this document must not lose.
        "reading": (
            f"Pass^{k} is the chance that all {k} consecutive runs of one task pass "
            f"(mean over {len(judged)} judged task(s)); Pass@{k} is the chance that at "
            f"least one does. Production stability is the first number. Neither is a "
            f"statistical significance test — that is `eval compare`'s job."
        ),
    }


@dataclass
class Thresholds:
    """Every number a gate compares against, all of them declared by the caller."""

    min_pass_pow_k: float | None = None
    min_chains: int | None = None
    max_error_rate: float | None = None
    max_infra_share: float | None = None
    max_p95_seconds: float | None = None
    max_mean_cost: float | None = None

    def declared(self) -> list[str]:
        return [
            name
            for name in (
                "min_pass_pow_k",
                "min_chains",
                "max_error_rate",
                "max_infra_share",
                "max_p95_seconds",
                "max_mean_cost",
            )
            if getattr(self, name) is not None
        ]


def breaches(report: Mapping[str, Any], thresholds: Thresholds) -> list[str]:
    """Every way this report fails the gate, as sentences a reader can act on."""
    totals = report["totals"]
    found: list[str] = []
    if totals["chainsInsufficient"]:
        for row in report["chains"]:
            if row["insufficient"]:
                found.append(row["insufficient"])

    def below(name: str, reading: float | None, floor: float) -> None:
        if reading is None:
            found.append(
                f"{name}: the result carries no reading for it, so the gate cannot be "
                f"met; a missing measurement is not a passing one"
            )
        elif reading < floor:
            found.append(f"{name}: {reading} is below the declared floor {floor}")

    def above(name: str, reading: float | None, ceiling: float) -> None:
        if reading is None:
            found.append(
                f"{name}: the result carries no reading for it, so the gate cannot be met"
            )
        elif reading > ceiling:
            found.append(f"{name}: {reading} is above the declared ceiling {ceiling}")

    if thresholds.min_pass_pow_k is not None:
        below(f"pass^{report['k']}", totals["passPowK"], thresholds.min_pass_pow_k)
    if thresholds.min_chains is not None:
        if totals["chainsJudged"] < thresholds.min_chains:
            found.append(
                f"judged chains: {totals['chainsJudged']} is fewer than the declared "
                f"minimum {thresholds.min_chains}; one task repeated is not a population"
            )
    if thresholds.max_error_rate is not None:
        above("error rate", totals["errorRate"], thresholds.max_error_rate)
    if thresholds.max_infra_share is not None:
        for row in report["chains"]:
            if row["infraShare"] > thresholds.max_infra_share:
                found.append(
                    f"{row['chainId']}: {row['infraRuns']} run(s) were thrown out as "
                    f"infrastructure ({row['infraShare']:.2%}), above the declared ceiling "
                    f"{thresholds.max_infra_share:.2%}; a broken harness is not a verdict "
                    f"on the system either way"
                )
    if thresholds.max_p95_seconds is not None:
        above("p95 seconds", totals["p95Seconds"], thresholds.max_p95_seconds)
    if thresholds.max_mean_cost is not None:
        above("mean cost", totals["meanCost"], thresholds.max_mean_cost)
    return found


def gate(document: Mapping[str, Any], k: int, thresholds: Thresholds) -> tuple[dict, list[str]]:
    """`(report, breaches)`. An empty breach list is the only pass."""
    if not thresholds.declared():
        raise ReliabilityError(
            "no threshold was declared, so there is nothing to hold the result against. A "
            "gate with an implied number is this module deciding what 'reliable enough' "
            "means; declare `--min-pass-k` (and any guardrail) explicitly"
        )
    report = summarize(document, k)
    report["thresholds"] = {
        name: getattr(thresholds, name) for name in thresholds.declared()
    }
    found = breaches(report, thresholds)
    report["verdict"] = "held" if not found else "did_not_hold"
    report["breaches"] = found
    return report, found


def _parse_thresholds(args: argparse.Namespace) -> Thresholds:
    return Thresholds(
        min_pass_pow_k=args.min_pass_k,
        min_chains=args.min_chains,
        max_error_rate=args.max_error_rate,
        max_infra_share=args.max_infra_share,
        max_p95_seconds=args.max_p95_seconds,
        max_mean_cost=args.max_mean_cost,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.reliability",
        description=(
            "Report Pass@k and Pass^k over a paired-result.json and hold the result against "
            "the thresholds the caller declares."
        ),
    )
    parser.add_argument("--result", required=True, help="paired-result.json to judge")
    parser.add_argument("--k", type=int, required=True,
                        help="how many consecutive runs one claim is about")
    parser.add_argument("--min-pass-k", type=float, default=None,
                        help="the floor Pass^k must reach")
    parser.add_argument("--min-chains", type=int, default=None,
                        help="how many tasks must be judged")
    parser.add_argument("--max-error-rate", type=float, default=None,
                        help="ceiling on (failed + exhausted) / judged runs")
    parser.add_argument("--max-infra-share", type=float, default=None,
                        help="ceiling on the infrastructural share of one task's runs")
    parser.add_argument("--max-p95-seconds", type=float, default=None,
                        help="ceiling on the 95th percentile wall clock of one run")
    parser.add_argument("--max-mean-cost", type=float, default=None,
                        help="ceiling on the mean declared cost of one run")
    parser.add_argument("--out", default=None,
                        help="write the report here (JSON); stdout gets the summary either way")
    args = parser.parse_args(argv)

    try:
        document = json.loads(Path(args.result).read_text(encoding="utf-8"))
    except OSError as error:
        print(f"could not read {args.result}: {error}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as error:
        print(f"{args.result} is not JSON: {error}", file=sys.stderr)
        return 2
    if not isinstance(document, Mapping):
        print(f"{args.result} is not a result object", file=sys.stderr)
        return 2
    try:
        report, found = gate(document, args.k, _parse_thresholds(args))
    except ReliabilityError as error:
        print(f"cannot judge: {error}", file=sys.stderr)
        return 2

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

    totals = report["totals"]
    print(
        f"Pass^{args.k} {totals['passPowK']} (Pass@{args.k} {totals['passAtK']}) over "
        f"{totals['chainsJudged']} task(s), {totals['judgedRuns']} judged run(s)"
    )
    for line in found:
        print(f"  ✗ {line}")
    if not found:
        print("  ✓ held")
    return 0 if not found else 1


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
