"""Minimal CLI over the parser: `python cli.py --json FILE`."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kvparse import ParseError, parse  # noqa: E402


def main(argv: list) -> int:
    if len(argv) != 2 or argv[0] != "--json":
        print("usage: cli.py --json FILE", file=sys.stderr)
        return 2
    path = Path(argv[1])
    if not path.is_file():
        print(f"kvparse: no such file {path}", file=sys.stderr)
        return 2
    try:
        records = parse(path.read_text(encoding="utf-8"))
    except ParseError as error:
        print(f"kvparse: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"records": dict(records)}, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
