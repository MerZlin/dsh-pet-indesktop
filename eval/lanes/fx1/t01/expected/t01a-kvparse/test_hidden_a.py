"""Hidden battery for t01a (kvparse).

Derived only from `docs/FORMAT.md`: every case here is a sentence of the specification
that the shipped suite does not sample. This file never enters the agent's workspace
while it works; the verifier copies it into the grading shell afterwards.
"""
from __future__ import annotations

import unittest

from kvparse import ParseError, parse


class HiddenParserTests(unittest.TestCase):
    def test_quoted_equal_sign(self):
        self.assertEqual(parse('k = "a=b"\n'), [("k", "a=b")])

    def test_escaped_quote_inside_value(self):
        self.assertEqual(parse('k = "he said \\"hi\\""\n'), [("k", 'he said "hi"')])

    def test_continuation_joins_with_one_space(self):
        self.assertEqual(parse("k = a \\\nb\n"), [("k", "a b")])

    def test_quoted_value_keeps_padding(self):
        self.assertEqual(parse('k = "  padded  "\n'), [("k", "  padded  ")])

    def test_unterminated_quote_is_error(self):
        with self.assertRaises(ParseError):
            parse('k = "abc\n')

    def test_repeated_key_keeps_first_position(self):
        self.assertEqual(parse("a = 1\nb = 2\na = 3\n"), [("a", "3"), ("b", "2")])

    def test_trailing_text_after_quote_is_error(self):
        with self.assertRaises(ParseError):
            parse('k = "abc" junk\n')

    def test_quoted_hash_does_not_leak_into_following_records(self):
        self.assertEqual(
            parse('x = "a#b"\ny = 2\nz = 3\n'),
            [("x", "a#b"), ("y", "2"), ("z", "3")],
        )


if __name__ == "__main__":
    unittest.main()
