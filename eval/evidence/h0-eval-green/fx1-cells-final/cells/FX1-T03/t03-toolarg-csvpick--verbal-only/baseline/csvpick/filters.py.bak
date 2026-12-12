"""Row filtering. docs/CONTRACT.md is the specification."""
from __future__ import annotations


def keep_rows(rows: list, column: str, value: str) -> list:
    kept = []
    for row in rows:
        cell = row.get(column)
        if cell is None:
            continue
        if str(cell).strip() == value:
            kept.append(row)
    return kept
