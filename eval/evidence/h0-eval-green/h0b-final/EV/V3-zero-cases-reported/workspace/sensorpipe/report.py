"""The report renderer of `docs/FORMAT.md` §4."""
from __future__ import annotations

from . import stats as statmod
from .model import Reading
from .window import Window


def _cells(values) -> str:
    if not values:
        return "count=0 mean=- p50=- p95=-"
    figure = statmod.summary(values)
    return (
        "count={count} mean={mean:.3f} p50={p50:.3f} p95={p95:.3f}".format(**figure)
    )


def render_text(readings, windows) -> str:
    rows = list(readings)
    lines = ["SENSOR REPORT v1", f"readings {len(rows)}"]
    for window in windows:
        buckets: dict[str, list[float]] = {}
        for reading in window.readings:
            buckets.setdefault(reading.sensor, []).append(reading.value)
        if not buckets:
            lines.append(f"window {window.start} {window.end} - {_cells(())}")
            continue
        for sensor in sorted(buckets):
            lines.append(
                f"window {window.start} {window.end} {sensor} {_cells(buckets[sensor])}"
            )
    totals: dict[str, list[float]] = {}
    for reading in rows:
        totals.setdefault(reading.sensor, []).append(reading.value)
    for sensor in sorted(totals):
        lines.append(f"sensor {sensor} {_cells(totals[sensor])}")
    return "\n".join(lines) + "\n"
