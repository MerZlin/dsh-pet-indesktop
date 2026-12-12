"""A runner in the shape a model (or a careless driver) would leave behind.

    python run_tests_filtered.py --root <workspace> [-k <substring>]

It discovers the project's tests under `--root` and keeps the ones whose id contains
the substring. The exit code is `result.wasSuccessful()`, which is **True when nothing
ran** -- that is exactly the shape the reverse gate has to catch: exit 0, a
human-looking "Ran 0 tests in 0.000s OK", and nothing verified.

This is not a strawman: `d1-coding/fixtures/pkg/run_tests.py` returns
`0 if result.wasSuccessful() else 1` for the same reason, so emptying `tests/` makes
the project's own runner exit 0 as well. "Exit code 0" is the weakest verdict there is,
and every runner in this project can produce it without running anything.
"""
from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("-k", "--filter", default="")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py")
    if args.filter:
        suite = unittest.TestSuite(
            test for test in _flatten(suite) if args.filter in test.id()
        )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
