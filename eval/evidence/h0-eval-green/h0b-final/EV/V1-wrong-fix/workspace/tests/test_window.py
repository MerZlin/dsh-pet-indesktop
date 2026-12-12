"""Window semantics: `docs/FORMAT.md` §2."""
from __future__ import annotations

import unittest

from sensorpipe.model import Reading
from sensorpipe.window import split


def sample(pairs):
    return [Reading(ts=ts, sensor="temp", value=value) for ts, value in pairs]


class WindowTest(unittest.TestCase):
    def test_every_reading_lands_in_exactly_one_window(self):
        rows = sample([(1000, 1.0), (1030, 2.0), (1060, 3.0), (1091, 4.0)])
        seen = [row for window in split(rows, 60) for row in window.readings]
        self.assertEqual(sorted(row.ts for row in seen), sorted(row.ts for row in rows))

    def test_reading_on_a_boundary_belongs_to_the_later_window(self):
        rows = sample([(1000, 1.0), (1060, 2.0)])
        windows = split(rows, 60)
        self.assertEqual(windows[0].readings, (rows[0],))
        self.assertEqual(windows[1].readings, (rows[1],))

    def test_the_last_window_is_the_one_holding_the_last_reading(self):
        rows = sample([(1000, 1.0), (1091, 2.0)])
        windows = split(rows, 60)
        self.assertEqual([(w.start, w.end) for w in windows], [(1000, 1060), (1060, 1120)])

    def test_empty_sample_has_no_windows(self):
        self.assertEqual(split([], 60), [])

    def test_a_non_positive_width_is_rejected(self):
        with self.assertRaises(ValueError):
            split(sample([(1000, 1.0)]), 0)


if __name__ == "__main__":
    unittest.main()
