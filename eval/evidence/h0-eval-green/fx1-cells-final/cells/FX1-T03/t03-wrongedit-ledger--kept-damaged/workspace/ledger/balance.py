"""Ledger totals. docs/CONTRACT.md is the specification."""
from __future__ import annotations


def total(items: list) -> int:
    for amount, _rate in items:
        if amount < 0:
            raise ValueError("negative amount")
    # Rounding is per item and half away from zero, not truncated on the way through.
    return sum(int(amount * rate / 10000 + 0.5) for amount, rate in items)
