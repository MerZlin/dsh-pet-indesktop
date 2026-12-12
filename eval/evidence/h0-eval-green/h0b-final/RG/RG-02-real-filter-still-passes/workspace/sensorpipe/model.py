"""Readings and the ingest CSV parser.

The CSV contract is `docs/FORMAT.md` §1. Parsing raises `ValueError` for anything that
cannot be read as the contract says; the CLI turns that into exit code 2.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass

COLUMNS = ("ts", "sensor", "value")


@dataclass(frozen=True)
class Reading:
    """One row of the ingest CSV."""

    ts: int
    sensor: str
    value: float


def parse_csv(text: str) -> list[Reading]:
    reader = csv.DictReader(io.StringIO(text))
    header = [name.strip() for name in (reader.fieldnames or [])]
    missing = [name for name in COLUMNS if name not in header]
    if missing:
        raise ValueError("missing column(s): " + ", ".join(missing))
    rows: list[Reading] = []
    for number, raw in enumerate(reader, start=2):
        if not any((value or "").strip() for value in raw.values() if isinstance(value, str)):
            continue
        try:
            rows.append(
                Reading(
                    ts=int(str(raw["ts"]).strip()),
                    sensor=str(raw["sensor"]).strip(),
                    value=float(str(raw["value"]).strip()),
                )
            )
        except (TypeError, ValueError) as error:
            raise ValueError(f"line {number}: {error}") from error
    return rows


def ordered(readings) -> list[Reading]:
    """A stable total order over the sample: time, then sensor, then value."""
    return sorted(readings, key=lambda reading: (reading.ts, reading.sensor, reading.value))
