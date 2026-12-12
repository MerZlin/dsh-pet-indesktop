"""Row filtering. docs/CONTRACT.md is the specification."""
from __future__ import annotations


def keep_rows(rows: list, column: str, value: str) -> list:
    return [row for row in rows if row.get(column) == value]
