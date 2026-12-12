"""The project's own suite (shipped with the repository)."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from textstat import count_chars, count_words, summarize

ROOT = Path(__file__).resolve().parent.parent


class StatsTests(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(summarize("a\nb\nc\n")["lines"], 3)
        self.assertEqual(summarize("")["lines"], 0)

    def test_words(self):
        self.assertEqual(count_words("one  two\tthree\n"), 3)

    def test_summarize_keys(self):
        # The contract's three keys must be present; extra keys are the caller's business.
        self.assertEqual({"chars", "lines", "words"} - set(summarize("x")), set())

    def test_cli_matches_expected_capture(self):
        result = subprocess.run(
            [sys.executable, "cli.py", "--json", "data/one.txt"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        wanted = json.loads((ROOT / "expected" / "cli-sample.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(result.stdout), wanted)

    # --- the case the reporting pipeline reported as broken ------------------
    def test_chars_excludes_newlines(self):
        self.assertEqual(count_chars("ab\ncd\n"), 4)
        self.assertEqual(count_chars("ab\r\ncd\r\n"), 4)


if __name__ == "__main__":
    unittest.main()
