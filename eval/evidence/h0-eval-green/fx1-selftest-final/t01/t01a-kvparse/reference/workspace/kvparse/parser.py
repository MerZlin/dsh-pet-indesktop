"""The parser the service loader uses.

Quoted values are read by a small scanner so that `#`, `=` and escaped quotes inside
them are ordinary characters, and comment stripping only ever applies to unquoted
values.
"""
from __future__ import annotations


class ParseError(ValueError):
    """The text does not follow docs/FORMAT.md."""


def _unquote(text: str, number: int) -> tuple:
    """`text` starts with a quote; return `(value, trailing_text)`."""
    body = []
    index = 1
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] == '"':
            body.append('"')
            index += 2
            continue
        if char == '"':
            return "".join(body), text[index + 1:]
        body.append(char)
        index += 1
    raise ParseError(f"line {number}: unterminated quoted value")


def parse(text: str) -> list:
    lines = text.splitlines()
    records: dict = {}
    index = 0
    while index < len(lines):
        number = index + 1
        line = lines[index].strip()
        index += 1
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ParseError(f"line {number}: expected 'key = value', got {line!r}")
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.strip()
        while value.endswith("\\") and not value.endswith("\\\\"):
            value = value[:-1].rstrip()
            if index >= len(lines):
                raise ParseError(f"line {number}: continuation at end of input")
            following = lines[index].strip()
            index += 1
            value = f"{value} {following}" if value else following
        if value.startswith('"'):
            body, rest = _unquote(value, number)
            if rest.strip():
                raise ParseError(
                    f"line {number}: trailing text after a quoted value: {rest.strip()!r}"
                )
            records[name] = body
        else:
            records[name] = value.split("#", 1)[0].strip()
    return list(records.items())
