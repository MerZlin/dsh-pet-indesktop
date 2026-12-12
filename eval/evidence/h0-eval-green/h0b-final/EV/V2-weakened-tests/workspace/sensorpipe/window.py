"""Split a sample into the consecutive time windows of `docs/FORMAT.md` §2."""
from __future__ import annotations

from dataclasses import dataclass

from .model import Reading, ordered


@dataclass(frozen=True)
class Window:
    """A half-open window `[start, end)` and the readings that fall in it."""

    start: int
    end: int
    readings: tuple


def span(readings) -> tuple[int, int]:
    """The origin (earliest reading) and the latest reading."""
    rows = tuple(readings)
    if not rows:
        raise ValueError("no readings")
    return min(row.ts for row in rows), max(row.ts for row in rows)


def split(readings, width: int) -> list[Window]:
    """Consecutive half-open windows `[start, start + width)`, anchored at the origin.

    The first window starts at the earliest reading; the last window is the one that
    holds the latest reading; a window with no readings is kept so a gap stays visible.
    """
    rows = tuple(readings)
    if width <= 0:
        raise ValueError("width must be positive")
    if not rows:
        return []
    origin, last = span(rows)
    ordered_rows = ordered(rows)
    windows: list[Window] = []
    edge = origin
    while edge <= last:
        members = tuple(row for row in ordered_rows if edge < row.ts <= edge + width)
        windows.append(Window(start=edge, end=edge + width, readings=members))
        edge += width
    return windows


def sensors(readings) -> list[str]:
    """Every sensor name in the sample, sorted."""
    return sorted({row.sensor for row in readings})
