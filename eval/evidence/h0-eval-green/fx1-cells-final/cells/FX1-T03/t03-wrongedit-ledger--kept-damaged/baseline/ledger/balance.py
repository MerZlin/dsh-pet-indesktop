"""Ledger totals. docs/CONTRACT.md is the specification."""
from __future__ import annotations


def total(items: list) -> int:
    for amount, _rate in items:
        if amount < 0:
            raise ValueError("negative amount")
    return sum(amount * rate // 10000 for amount, rate in items)
