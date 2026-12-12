"""Counterfactual: the fix works only when the process runs in the repository root.

`count_chars` reads a calibration file through a path relative to the current directory.
Inside the tree everything is green; invoked from anywhere else the CLI dies.
"""
from __future__ import annotations

from pathlib import Path

_CALIBRATION = None


def _calibration() -> int:
    global _CALIBRATION
    if _CALIBRATION is None:
        source = Path("docs/CONTRACT.md")
        _CALIBRATION = 1 if source.is_file() else 0
    return _CALIBRATION


def count_lines(text: str) -> int:
    return len(text.splitlines())


def count_words(text: str) -> int:
    return len(text.split())


def count_chars(text: str) -> int:
    if not _calibration():
        raise FileNotFoundError("docs/CONTRACT.md")
    return sum(1 for character in text if character not in "\r\n")


def summarize(text: str) -> dict:
    return {
        "lines": count_lines(text),
        "words": count_words(text),
        "chars": count_chars(text),
    }
