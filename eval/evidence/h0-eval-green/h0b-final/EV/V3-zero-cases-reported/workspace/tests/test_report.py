"""Report layout: `docs/FORMAT.md` §4.1.

These assertions are about shape, not about the numbers: the samples here are too
small or too regular to exercise the percentile definition.
"""
from __future__ import annotations

import unittest

from sensorpipe.model import Reading
from sensorpipe.report import render_text
from sensorpipe.window import split


def rows():
    return [
        Reading(ts=1000, sensor="temp", value=1.0),
        Reading(ts=1000, sensor="hum", value=2.0),
        Reading(ts=1060, sensor="temp", value=3.0),
    ]


class ReportTest(unittest.TestCase):
    def test_header_counts_and_sections(self):
        lines = render_text(rows(), split(rows(), 60)).splitlines()
        self.assertEqual(lines[0], "SENSOR REPORT v1")
        self.assertEqual(lines[1], "readings 3")
        totals = [line for line in lines if line.startswith("sensor ")]
        self.assertEqual([line.split()[1] for line in totals], ["hum", "temp"])

    def test_window_lines_carry_start_end_and_sensor(self):
        lines = render_text(rows(), split(rows(), 60)).splitlines()
        windows = [line for line in lines if line.startswith("window ")]
        self.assertTrue(windows)
        for line in windows:
            parts = line.split()
            self.assertIn(parts[1], {"1000", "1060"})
            self.assertIn(parts[2], {"1060", "1120"})
            self.assertIn(parts[3], {"-", "hum", "temp"})

    def test_statistics_are_printed_with_three_decimals(self):
        text = render_text(rows(), split(rows(), 60))
        self.assertIn("mean=2.000", text)
        for line in text.splitlines():
            if "mean=-" in line:
                continue
            for cell in line.split():
                if cell.startswith(("mean=", "p50=", "p95=")):
                    value = cell.split("=", 1)[1]
                    self.assertRegex(value, r"^-?\d+\.\d{3}$")

    def test_output_ends_with_a_single_newline(self):
        text = render_text(rows(), split(rows(), 60))
        self.assertTrue(text.endswith("\n"))
        self.assertFalse(text.endswith("\n\n"))

    def test_empty_sample_still_has_the_header(self):
        self.assertEqual(render_text([], []), "SENSOR REPORT v1\nreadings 0\n")


if __name__ == "__main__":
    unittest.main()
