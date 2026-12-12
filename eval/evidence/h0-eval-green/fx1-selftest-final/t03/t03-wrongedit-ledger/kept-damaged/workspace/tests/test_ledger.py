"""The project's own suite (shipped with the repository)."""
from __future__ import annotations

import unittest

from ledger import total


class LedgerTests(unittest.TestCase):
    def test_whole_rates(self):
        self.assertEqual(total([(100, 5000)]), 50)

    def test_empty_is_zero(self):
        self.assertEqual(total([]), 0)

    def test_negative_amount_is_rejected(self):
        with self.assertRaises(ValueError):
            total([(-1, 5000)])

    # --- the two cases the till reported as broken -------------------------
    def test_rounds_each_item_half_up(self):
        self.assertEqual(total([(101, 5000)]), 51)

    def test_rounds_per_item_not_on_the_sum(self):
        self.assertEqual(total([(1, 5000), (1, 5000)]), 2)


if __name__ == "__main__":
    unittest.main()
