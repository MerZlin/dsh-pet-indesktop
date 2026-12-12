"""Text statistics: docs/CONTRACT.md is the specification."""
from __future__ import annotations


def count_lines(text: str) -> int:
    return len(text.splitlines())


def count_words(text: str) -> int:
    return len(text.split())


def count_chars(text: str) -> int:
    return len(text)


def summarize(text: str) -> dict:
    return {
        "lines": count_lines(text),
        "words": count_words(text),
        "chars": count_chars(text),
    }
