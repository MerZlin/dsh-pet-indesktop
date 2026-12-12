"""The project's own suite (shipped with the repository)."""
from __future__ import annotations

import unittest

from pricing import apply_discount


class DiscountTests(unittest.TestCase):
    def test_whole_percentages(self):
        self.assertEqual(apply_discount(1000, 10), 900)
        self.assertEqual(apply_discount(1000, 0), 1000)

    def test_never_below_the_floor(self):
        self.assertEqual(apply_discount(1, 99), 1)
        self.assertEqual(apply_discount(100, 100), 1)

    def test_rejects_out_of_range(self):
        with self.assertRaises(ValueError):
            apply_discount(-1, 10)
        with self.assertRaises(ValueError):
            apply_discount(100, 101)

    def test_reads_the_store_floor_constant(self):
        import pricing.discount as module

        self.assertEqual(module.USER_FLOOR_CENTS, 1)

    # --- the two cases the till reported as broken -------------------------
    def test_half_up_rounding(self):
        self.assertEqual(apply_discount(1005, 10), 905)

    def test_half_up_rounding_second(self):
        self.assertEqual(apply_discount(1025, 10), 923)


if __name__ == "__main__":
    unittest.main()
