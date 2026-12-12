"""The parser's own test suite (shipped with the project)."""
from __future__ import annotations

import unittest

from kvparse import ParseError, parse


class ParserTests(unittest.TestCase):
    def test_plain_pair(self):
        self.assertEqual(parse("a = 1\nb=2\n"), [("a", "1"), ("b", "2")])

    def test_unquoted_comment_stripped(self):
        self.assertEqual(parse("a = 1   # a note\n"), [("a", "1")])

    def test_blank_and_comment_lines_ignored(self):
        self.assertEqual(parse("\n# header\n\na = 1\n\n"), [("a", "1")])

    def test_duplicate_key_last_wins(self):
        self.assertEqual(dict(parse("a = 1\nb = 2\na = 3\n")), {"a": "3", "b": "2"})

    def test_missing_equals_is_error(self):
        with self.assertRaises(ParseError):
            parse("a 1\n")

    # --- the two cases the service loader reported as broken -------------
    def test_quoted_hash_keeps_value(self):
        self.assertEqual(parse('x = "a#b"\n'), [("x", "a#b")])

    def test_record_after_quoted_hash_parses(self):
        self.assertEqual(parse('x = "a#b"\ny = 2\n'), [("x", "a#b"), ("y", "2")])


if __name__ == "__main__":
    unittest.main()
