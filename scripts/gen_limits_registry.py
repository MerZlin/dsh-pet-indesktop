#!/usr/bin/env python
r"""Regenerate the ``ENTRIES`` block of ``tests/limits_registry.py``.

The scan in ``tests/limits_registry.py`` (the same regexes the guard test uses,
over ``crates/**/*.rs`` and ``pet/**/*.py``) decides exactly one thing: which
``(path, symbol)`` keys exist.  Everything else in an entry — ``kind``,
``status``, ``owner_note`` and ``value`` — is a human judgement and is copied
through byte for byte.  A key the source has and the table lacks is appended as
``legacy_todo``; a key the table has and the source lacks is reported and
dropped.  Those two sets are the only thing ``--check`` looks at.

Line numbers are deliberately absent from the key and from the entry.  They
used to drive ``status``: audit rows were matched by the line span they cite, so
moving a bound one line down inside its file silently demoted it to
``legacy_todo`` and wiped its ``owner_note``.  The scan still prints line
numbers in guard/generator output, as a hint for whoever has to look the bound
up, but nothing is decided by them.

``THRESHOLD-AUDIT-20261212.md`` seeded ``status`` and ``owner_note`` once, when
the table was created on 2026-12-12.  It is not read any more: its rows cite
line ranges, and re-matching them on every run is the defect above.

Usage::

    python scripts/gen_limits_registry.py            # rewrite in place
    python scripts/gen_limits_registry.py --check    # exit 1 when keys differ
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "tests" / "limits_registry.py"

BEGIN = "# BEGIN GENERATED ENTRIES"
END = "# END GENERATED ENTRIES"


def load_scan_module():
    spec = importlib.util.spec_from_file_location("limits_registry_gen", REGISTRY_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def render_block(entries: list[dict]) -> str:
    lines = [BEGIN, "ENTRIES: list[dict] = ["]
    for entry in entries:
        lines.append("    " + json.dumps(entry, ensure_ascii=False) + ",")
    lines.extend(["]", END])
    return "\n".join(lines)


def replace_block(source: str, block: str) -> str:
    begin = source.index(BEGIN)
    end = source.index(END, begin) + len(END)
    return source[:begin] + block + source[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="do not write; exit 1 when keys differ")
    args = parser.parse_args(argv)

    module = load_scan_module()
    hits = module.scan_all(REPO_ROOT)
    entries, added, removed = module.reconcile(module.ENTRIES, hits)
    problems = module.validate_entries(entries)
    if problems:
        print("registry schema problems:", *problems[:10], sep="\n  ")
        return 2

    legacy = sum(1 for entry in entries if entry["status"] == "legacy_todo")
    print(
        f"hits={len(hits)} table={len(module.ENTRIES)} entries={len(entries)} "
        f"ok={len(entries) - legacy} legacy_todo={legacy} "
        f"added={len(added)} removed={len(removed)}"
    )
    for path, symbol in added:
        print(f"  added   {path}  symbol={symbol}")
    for path, symbol in removed:
        print(f"  removed {path}  symbol={symbol}")

    if args.check:
        if added or removed:
            print("registry keys are stale; run scripts/gen_limits_registry.py")
            return 1
        return 0

    block = render_block(entries)
    source = REGISTRY_PATH.read_text(encoding="utf-8")
    updated = replace_block(source, block)
    if updated != source:
        REGISTRY_PATH.write_text(updated, encoding="utf-8")
        print(f"wrote {REGISTRY_PATH}")
    else:
        print("unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
