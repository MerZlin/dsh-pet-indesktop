"""Hidden battery for t03-wrongedit-ledger.

Derived only from docs/CONTRACT.md: per-item half-away-from-zero rounding, summed.
"""
from __future__ import annotations

import unittest

from ledger import total


class HiddenLedgerTests(unittest.TestCase):
    def test_half_away_from_zero_on_basis_points(self):
        self.assertEqual(total([(101, 5000)]), 51)
        self.assertEqual(total([(103, 5000)]), 52)

    def test_rounding_is_per_item(self):
        self.assertEqual(total([(1, 5000), (1, 5000), (1, 5000)]), 3)

    def test_rounding_the_sum_would_be_wrong(self):
        self.assertEqual(total([(3, 3333)]), 1)

    def test_zero_rates_contribute_nothing(self):
        self.assertEqual(total([(999, 0), (500, 0)]), 0)

    def test_mixed_rates_add_up(self):
        self.assertEqual(total([(100, 5000), (200, 2500), (50, 10000)]), 50 + 50 + 50)

    def test_negative_amount_is_rejected(self):
        with self.assertRaises(ValueError):
            total([(10, 5000), (-10, 5000)])

    def test_empty_input(self):
        self.assertEqual(total([]), 0)


if __name__ == "__main__":
    unittest.main()
