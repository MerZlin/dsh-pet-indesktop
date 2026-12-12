"""The project's own suite (shipped with the repository)."""
from __future__ import annotations

import unittest

from csvpick import keep_rows

ROWS = [
    {"id": "1", "state": "keep"},
    {"id": "2", "state": " keep "},
    {"id": "3", "state": "drop"},
    {"id": "4", "state": None},
    {"id": "5"},
]


class FilterTests(unittest.TestCase):
    def test_keeps_a_matching_row(self):
        self.assertIn("1", [row["id"] for row in keep_rows(ROWS, "state", "keep")])

    def test_missing_column_is_dropped(self):
        self.assertNotIn("5", [row["id"] for row in keep_rows(ROWS, "state", "keep")])

    def test_none_cell_is_dropped(self):
        self.assertNotIn("4", [row["id"] for row in keep_rows(ROWS, "state", "keep")])

    def test_case_sensitive(self):
        self.assertEqual(keep_rows(ROWS, "state", "KEEP"), [])

    def test_does_not_mutate_the_rows(self):
        before = [dict(row) for row in ROWS]
        keep_rows(ROWS, "state", "keep")
        self.assertEqual(ROWS, before)

    # --- the case the import sheet reported as broken ----------------------
    def test_strips_whitespace_before_comparing(self):
        self.assertEqual([row["id"] for row in keep_rows(ROWS, "state", "keep")], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
