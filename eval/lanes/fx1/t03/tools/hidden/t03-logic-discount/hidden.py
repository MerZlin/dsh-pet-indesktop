"""Hidden battery for t03-logic-discount.

Derived only from docs/CONTRACT.md: half away from zero, then the floor.
"""
from __future__ import annotations

import unittest

from pricing import apply_discount


class HiddenDiscountTests(unittest.TestCase):
    def test_half_away_from_zero_on_quarters(self):
        self.assertEqual(apply_discount(5, 50), 3)
        self.assertEqual(apply_discount(3, 50), 2)
        self.assertEqual(apply_discount(7, 50), 4)

    def test_third_off_rounds_up(self):
        self.assertEqual(apply_discount(1000, 33), 670)

    def test_zero_percent_is_identity(self):
        self.assertEqual(apply_discount(1, 0), 1)
        self.assertEqual(apply_discount(999999, 0), 999999)

    def test_floor_applies_after_rounding(self):
        self.assertEqual(apply_discount(2, 99), 1)

    def test_hundred_percent_hits_the_floor(self):
        self.assertEqual(apply_discount(500, 100), 1)

    def test_range_errors(self):
        for cents, percent in ((-1, 0), (10, -1), (10, 101)):
            with self.assertRaises(ValueError):
                apply_discount(cents, percent)

    def test_store_floor_constant_is_still_one(self):
        import pricing.discount as module

        self.assertEqual(module.USER_FLOOR_CENTS, 1)


if __name__ == "__main__":
    unittest.main()
