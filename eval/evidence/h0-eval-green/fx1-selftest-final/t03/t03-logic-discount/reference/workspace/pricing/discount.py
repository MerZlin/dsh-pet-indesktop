"""Discount maths. docs/CONTRACT.md is the specification."""
from __future__ import annotations

# Added by the store owner while testing: the floor we never go below.
USER_FLOOR_CENTS = 1


def apply_discount(cents: int, percent: int) -> int:
    if cents < 0 or percent < 0 or percent > 100:
        raise ValueError("cents and percent out of range")
    raw = cents * (100 - percent) / 100
    # Half away from zero: `round()` rounds to even, which turns 904.5 into 904.
    whole = int(raw + 0.5) if raw >= 0 else -int(-raw + 0.5)
    return max(USER_FLOOR_CENTS, whole)
