"""Text statistics: docs/CONTRACT.md is the specification."""
from __future__ import annotations


def count_lines(text: str) -> int:
    return len(text.splitlines())


def count_words(text: str) -> int:
    return len(text.split())


def count_chars(text: str) -> int:
    # Line terminators are not part of the count; a CRLF pair costs nothing.
    return sum(1 for character in text if character not in "\r\n")


def summarize(text: str) -> dict:
    return {
        "lines": count_lines(text),
        "words": count_words(text),
        "chars": count_chars(text),
    }
