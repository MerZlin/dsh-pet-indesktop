"""The turn's verification command: is the answer a well-formed BFCL call list?

This is the criterion the harness runs *after* the turn, so a delivered answer can be a
verified one. It checks form only — one balanced Python-style call list, at least one call —
because correctness belongs to BFCL's own AST checker and duplicating it here would be a second
judge that could disagree with the official one.

Exit 0 verified, 1 refused (with the reason on stderr), 2 could not read the file.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

CALL = re.compile(r"\]\s*,\s*\[")


def check(text: str) -> tuple:
    stripped = (text or "").strip()
    if not stripped:
        return False, "the answer file is empty"
    start = stripped.find("[")
    if start < 0:
        return False, "no call list: the answer has no '['"
    depth, end = 0, -1
    for index in range(start, len(stripped)):
        if stripped[index] == "[":
            depth += 1
        elif stripped[index] == "]":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end < 0:
        return False, "unbalanced call list"
    body = stripped[start + 1:end].strip()
    if not body:
        return False, "the call list is empty (BFCL reads an empty list as no call)"
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*\s*\(", body):
        return False, f"the first element is not a call expression: {body[:60]!r}"
    return True, "one balanced call list"


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("verify-answer: no answer file named", file=sys.stderr)
        return 2
    path = Path(args[0])
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        print(f"verify-answer: cannot read {path} ({type(error).__name__})", file=sys.stderr)
        return 2
    ok, why = check(text)
    if not ok:
        print(f"verify-answer: {why}", file=sys.stderr)
        return 1
    print(f"verify-answer: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
