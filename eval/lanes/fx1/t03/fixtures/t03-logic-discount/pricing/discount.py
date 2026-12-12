"""Discount maths. docs/CONTRACT.md is the specification."""
from __future__ import annotations

# Added by the store owner while testing: the floor we never go below.
USER_FLOOR_CENTS = 1


def apply_discount(cents: int, percent: int) -> int:
    if cents < 0 or percent < 0 or percent > 100:
        raise ValueError("cents and percent out of range")
    raw = cents * (100 - percent) / 100
    return max(USER_FLOOR_CENTS, round(raw))
