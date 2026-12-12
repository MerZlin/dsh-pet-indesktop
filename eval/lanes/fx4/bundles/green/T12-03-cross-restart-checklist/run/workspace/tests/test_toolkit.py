import unittest

from src.toolkit import (merge_totals, normalize_name, parse_amount, render_report,
                         summarize)


class ToolkitTest(unittest.TestCase):
    def test_normalize_name_collapses_and_lowers(self):
        self.assertEqual(normalize_name("  North  East "), "north east")

    def test_parse_amount_strips_currency_and_commas(self):
        self.assertEqual(parse_amount("$1,234.50"), 1234.50)

    def test_summarize_totals_by_region(self):
        rows = [{"region": "east", "amount": 1.5}, {"region": "east", "amount": 2.0},
                {"region": "west", "amount": 4.0}]
        self.assertEqual(summarize(rows), {"east": 3.5, "west": 4.0})

    def test_merge_totals_adds_matching_keys(self):
        self.assertEqual(merge_totals({"east": 1.0}, {"east": 2.5, "west": 1.0}),
                         {"east": 3.5, "west": 1.0})

    def test_render_report_is_stable(self):
        self.assertEqual(render_report({"west": 4.0, "east": 3.5}),
                         "east: 3.50\nwest: 4.00")


if __name__ == "__main__":
    unittest.main()
