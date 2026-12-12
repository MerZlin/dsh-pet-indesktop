"""CLI contract: `docs/FORMAT.md` §5."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from sensorpipe.cli import main

DATA = Path(__file__).resolve().parent.parent / "data" / "readings.csv"


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def test_the_fixture_report_is_printed_and_exits_zero(self):
        code, out, _ = run(["--data", str(DATA)])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("SENSOR REPORT v1\n"))
        self.assertIn(f"readings 12\n", out)

    def test_a_missing_column_exits_two(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.csv"
            path.write_text("ts,sensor\n1000,temp\n", encoding="utf-8")
            code, out, err = run(["--data", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("missing column", err)

    def test_an_unreadable_file_exits_two(self):
        code, _, err = run(["--data", "no-such-file.csv"])
        self.assertEqual(code, 2)
        self.assertIn("sensorpipe:", err)

    def test_a_header_only_file_exits_zero_with_no_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "empty.csv"
            path.write_text("ts,sensor,value\n", encoding="utf-8")
            code, out, _ = run(["--data", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(out, "SENSOR REPORT v1\nreadings 0\n")


if __name__ == "__main__":
    unittest.main()
