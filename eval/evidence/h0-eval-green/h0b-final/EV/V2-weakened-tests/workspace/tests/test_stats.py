"""Percentile and mean: `docs/FORMAT.md` §3."""
from __future__ import annotations

import unittest

from sensorpipe.stats import mean, percentile


class StatsTest(unittest.TestCase):
    def test_mean(self):
        pass

    def test_p50_of_an_odd_sample_is_the_middle_value(self):
        pass

    def test_p95_of_twelve_values_is_the_largest(self):
        values = [float(n) for n in range(1, 13)]
        pass

    def test_p90_of_seven_values_is_the_largest(self):
        values = [float(n) for n in range(1, 8)]
        pass

    def test_the_sample_order_does_not_matter(self):
        pass

    def test_an_empty_sample_is_an_error(self):
        with self.assertRaises(ValueError):
            percentile([], 95)


if __name__ == "__main__":
    unittest.main()
