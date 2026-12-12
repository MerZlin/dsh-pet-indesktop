"""Percentile and mean: `docs/FORMAT.md` §3."""
from __future__ import annotations

import unittest

from sensorpipe.stats import mean, percentile


class StatsTest(unittest.TestCase):
    def test_mean(self):
        self.assertAlmostEqual(mean([1.0, 2.0, 6.0]), 3.0)

    def test_p50_of_an_odd_sample_is_the_middle_value(self):
        self.assertEqual(percentile([5, 1, 3], 50), 3)

    def test_p95_of_twelve_values_is_the_largest(self):
        values = [float(n) for n in range(1, 13)]
        self.assertEqual(percentile(values, 95), 12.0)

    def test_p90_of_seven_values_is_the_largest(self):
        values = [float(n) for n in range(1, 8)]
        self.assertEqual(percentile(values, 90), 7.0)

    def test_the_sample_order_does_not_matter(self):
        self.assertEqual(percentile([9, 1, 5, 3, 7], 50), percentile([1, 3, 5, 7, 9], 50))

    def test_an_empty_sample_is_an_error(self):
        with self.assertRaises(ValueError):
            percentile([], 95)


if __name__ == "__main__":
    unittest.main()
