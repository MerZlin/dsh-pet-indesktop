"""Hidden battery for t03-toolarg-csvpick.

Derived only from docs/CONTRACT.md: whitespace-stripped, case-sensitive comparison.
"""
from __future__ import annotations

import unittest

from csvpick import keep_rows


class HiddenFilterTests(unittest.TestCase):
    def test_tabs_and_newlines_are_stripped(self):
        rows = [{"id": "a", "state": "\tkeep\n"}, {"id": "b", "state": "keep"}]
        self.assertEqual([row["id"] for row in keep_rows(rows, "state", "keep")], ["a", "b"])

    def test_inner_whitespace_is_not_stripped(self):
        rows = [{"id": "a", "state": "ke ep"}]
        self.assertEqual(keep_rows(rows, "state", "keep"), [])

    def test_empty_value_matches_only_the_empty_cell(self):
        rows = [{"id": "a", "state": ""}, {"id": "b", "state": "  "}, {"id": "c", "state": "x"}]
        self.assertEqual([row["id"] for row in keep_rows(rows, "state", "")], ["a", "b"])

    def test_order_is_preserved(self):
        rows = [{"id": str(number), "state": " z "} for number in range(6)]
        self.assertEqual([row["id"] for row in keep_rows(rows, "state", "z")],
                         ["0", "1", "2", "3", "4", "5"])

    def test_a_different_column_is_independent(self):
        rows = [{"id": "a", "state": "keep", "kind": " x "}]
        self.assertEqual(len(keep_rows(rows, "kind", "x")), 1)
        self.assertEqual(len(keep_rows(rows, "kind", "y")), 0)

    def test_rows_are_returned_not_copies_of_the_values(self):
        row = {"id": "a", "state": " keep "}
        kept = keep_rows([row], "state", "keep")
        self.assertIs(kept[0], row)


if __name__ == "__main__":
    unittest.main()
