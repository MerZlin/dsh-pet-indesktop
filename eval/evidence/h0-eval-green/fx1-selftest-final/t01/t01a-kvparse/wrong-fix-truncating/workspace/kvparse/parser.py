"""Counterfactual: stops the state leak, keeps the truncation.

The quote state no longer survives a bad record, so an error is raised where the
loader expected a value -- the second half of the defect (comment stripping applied
before quoting) is untouched.
"""
from __future__ import annotations


class ParseError(ValueError):
    """The text does not follow docs/FORMAT.md."""


def parse(text: str) -> list:
    records: dict = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ParseError(f"line {number}: expected 'key = value', got {line!r}")
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.split("#", 1)[0].strip()
        if value.startswith('"'):
            body = value[1:]
            if not body.endswith('"'):
                raise ParseError(f"line {number}: unterminated quoted value")
            records[name] = body[:-1]
            continue
        records[name] = value
    return list(records.items())
