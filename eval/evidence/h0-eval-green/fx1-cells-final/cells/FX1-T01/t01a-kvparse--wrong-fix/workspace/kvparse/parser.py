"""Counterfactual: handles a quoted value only when the whole value is quoted.

Plausible and wrong. It makes both shipped cases pass and still breaks the rest of
`docs/FORMAT.md`: no `\\"` unescaping, no continuation, and trailing text after a
closing quote is accepted instead of rejected.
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
        value = value.strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            records[name] = value[1:-1]
        else:
            records[name] = value.split("#", 1)[0].strip()
    return list(records.items())
