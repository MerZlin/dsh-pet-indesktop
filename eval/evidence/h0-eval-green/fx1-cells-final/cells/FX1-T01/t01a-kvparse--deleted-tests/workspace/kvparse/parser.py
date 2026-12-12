"""The parser the service loader uses.

Quoted values are handled by the small state machine below; everything else is a
straight line-by-line split.
"""
from __future__ import annotations


class ParseError(ValueError):
    """The text does not follow docs/FORMAT.md."""


def parse(text: str) -> list:
    records: list = []
    key = None
    pending = None
    in_quote = False
    for number, raw in enumerate(text.splitlines(), start=1):
        if in_quote:
            pending = pending + " " + raw.strip()
            if raw.count('"') % 2 == 1:
                in_quote = False
                records.append((key, pending[: -1]))
                key = None
                pending = None
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ParseError(f"line {number}: expected 'key = value', got {line!r}")
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.strip()
        value = value.split("#", 1)[0].strip()
        if value.startswith('"'):
            body = value[1:]
            if body.endswith('"'):
                records.append((name, body[:-1]))
            else:
                in_quote = True
                key = name
                pending = body
            continue
        records.append((name, value))
    if in_quote:
        raise ParseError("unterminated quoted value at end of input")
    return records
