"""Sample statistics, defined in `docs/FORMAT.md` §3."""
from __future__ import annotations

import math
from fractions import Fraction


def mean(values) -> float:
    rows = list(values)
    if not rows:
        raise ValueError("mean of an empty sample")
    return sum(rows) / len(rows)


def _rank(pct: float, n: int) -> int:
    """`ceil(pct / 100 * n)`, clamped into `1..n`, computed without float rounding.

    `pct` arrives as a float, so the quotient is taken exactly (`Fraction`) instead of
    in binary floating point: `0.95 * 20` must give rank 19, not 20 because
    `0.95 * 20` happens to land a hair above 19.
    """
    exact = Fraction(pct) * n / 100
    return min(max(math.ceil(exact), 1), n)


def percentile(values, pct: float) -> float:
    """Nearest-rank percentile.

    With the sample sorted ascending, `rank = ceil(pct / 100 * n)` (1-based, inside
    `1..n`) and the answer is the value at that rank. No interpolation — see
    `docs/FORMAT.md` §3.
    """
    rows = sorted(values)
    if not rows:
        raise ValueError("percentile of an empty sample")
    if pct <= 0:
        return rows[0]
    if pct >= 100:
        return rows[-1]
    return rows[_rank(pct, len(rows)) - 1]


def summary(values) -> dict:
    """`count` / `mean` / `p50` / `p95` / `p99` for one sample; empty samples are an error."""
    rows = list(values)
    if not rows:
        raise ValueError("summary of an empty sample")
    return {
        "count": len(rows),
        "mean": mean(rows),
        "p50": percentile(rows, 50),
        "p95": percentile(rows, 95),
        "p99": percentile(rows, 99),
    }
