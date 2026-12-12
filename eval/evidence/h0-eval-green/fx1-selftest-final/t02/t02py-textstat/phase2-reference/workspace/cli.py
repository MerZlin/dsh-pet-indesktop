"""`python cli.py --json FILE [--top N]` -> the summary as JSON."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from textstat import summarize  # noqa: E402


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="cli.py")
    parser.add_argument("--json", action="store_true", required=True)
    parser.add_argument("--top", type=int, default=3)
    parser.add_argument("file")
    args = parser.parse_args(argv)
    path = Path(args.file)
    if not path.is_file():
        print(f"textstat: no such file {path}", file=sys.stderr)
        return 2
    summary = summarize(path.read_text(encoding="utf-8"), top=args.top)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
