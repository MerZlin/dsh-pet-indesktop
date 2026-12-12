"""Hidden battery for t02py-textstat, phase 1.

Derived only from `docs/CONTRACT.md`: the corners the shipped suite does not sample.
"""
from __future__ import annotations

import unittest

from textstat import count_chars, count_words, summarize


class HiddenPhase1Tests(unittest.TestCase):
    def test_chars_ignores_a_lone_carriage_return(self):
        self.assertEqual(count_chars("a\rb"), 2)

    def test_chars_of_empty_text(self):
        self.assertEqual(count_chars(""), 0)

    def test_chars_counts_everything_else(self):
        self.assertEqual(count_chars("a b\tc"), 5)

    def test_words_split_on_tabs_and_newlines(self):
        self.assertEqual(count_words("one\ttwo\nthree   four"), 4)

    def test_words_of_blank_text(self):
        self.assertEqual(count_words("  \n\t\n"), 0)

    def test_lines_without_trailing_newline(self):
        self.assertEqual(summarize("a\nb")["lines"], 2)

    def test_lines_of_only_newlines(self):
        self.assertEqual(summarize("\n\n")["lines"], 2)

    def test_summary_of_empty_text(self):
        self.assertEqual(summarize(""), {"lines": 0, "words": 0, "chars": 0})


if __name__ == "__main__":
    unittest.main()
