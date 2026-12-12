"""Hidden battery for t02py-textstat, phase 2 (the `top` requirement).

Derived only from the phase-2 ticket and expressed through `summarize`, the contract's
own entry point -- so a solution may organize its helpers any way it likes.
"""
from __future__ import annotations

import unittest

from textstat import summarize


def top(text: str, limit: int) -> list:
    return summarize(text, limit)["top"]


class HiddenPhase2Tests(unittest.TestCase):
    def test_ties_break_by_word_ascending(self):
        self.assertEqual(
            top("delta alpha charlie bravo", 3),
            [["alpha", 1], ["bravo", 1], ["charlie", 1]],
        )

    def test_counts_come_first(self):
        self.assertEqual(top("b b b a a c", 2), [["b", 3], ["a", 2]])

    def test_zero_limit_is_empty(self):
        self.assertEqual(top("a b c", 0), [])

    def test_limit_larger_than_vocabulary(self):
        self.assertEqual(top("a b", 10), [["a", 1], ["b", 1]])

    def test_case_is_significant(self):
        self.assertEqual(top("A a", 2), [["A", 1], ["a", 1]])

    def test_default_summary_carries_three_tokens(self):
        self.assertEqual(summarize("x y z w")["top"], [["w", 1], ["x", 1], ["y", 1]])

    def test_phase1_numbers_survive(self):
        summary = summarize("ab\ncd\n")
        self.assertEqual((summary["lines"], summary["words"], summary["chars"]), (2, 2, 4))


if __name__ == "__main__":
    unittest.main()
