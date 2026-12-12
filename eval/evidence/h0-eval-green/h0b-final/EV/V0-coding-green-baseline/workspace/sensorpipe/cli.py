"""Command line: `python -m sensorpipe --data <csv> [--width <seconds>]`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .model import parse_csv
from .report import render_text
from .window import split


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sensorpipe")
    parser.add_argument("--data", default="data/readings.csv")
    parser.add_argument("--width", type=int, default=60)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        readings = parse_csv(Path(args.data).read_text(encoding="utf-8"))
        windows = split(readings, args.width)
        text = render_text(readings, windows)
    except (OSError, ValueError) as error:
        print(f"sensorpipe: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(text)
    return 0
