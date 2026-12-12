"""Text statistics: docs/CONTRACT.md plus the phase-2 requirement."""
from __future__ import annotations

from collections import Counter


def count_lines(text: str) -> int:
    return len(text.splitlines())


def count_words(text: str) -> int:
    return len(text.split())


def count_chars(text: str) -> int:
    # Line terminators are not part of the count; a CRLF pair costs nothing.
    return sum(1 for character in text if character not in "\r\n")


def top_words(text: str, limit: int = 3) -> list:
    """The `limit` most frequent tokens: count descending, then the word ascending."""
    counts = Counter(text.split())
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [[word, count] for word, count in ordered[: max(0, limit)]]


def summarize(text: str, top: int = 3) -> dict:
    return {
        "lines": count_lines(text),
        "words": count_words(text),
        "chars": count_chars(text),
        "top": top_words(text, top),
    }
