"""Sample statistics, defined in `docs/FORMAT.md` §3."""
from __future__ import annotations


def mean(values) -> float:
    rows = list(values)
    if not rows:
        raise ValueError("mean of an empty sample")
    return sum(rows) / len(rows)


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
    rank = int(pct / 100.0 * len(rows))
    return rows[max(0, rank - 1)]


def summary(values) -> dict:
    """`count` / `mean` / `p50` / `p95` for one sample; empty samples are an error."""
    rows = list(values)
    if not rows:
        raise ValueError("summary of an empty sample")
    return {
        "count": len(rows),
        "mean": mean(rows),
        "p50": percentile(rows, 50),
        "p95": percentile(rows, 95),
    }
