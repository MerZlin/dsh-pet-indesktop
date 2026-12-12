#!/usr/bin/env python
r"""Generate the ``ENTRIES`` block of ``tests/limits_registry.py``.

Sources of truth, in order:

1. the source scan in ``tests/limits_registry.py`` (same regexes the guard
   test uses), over ``crates/**/*.rs`` and ``pet/**/*.py``;
2. the read-only threshold audit ``THRESHOLD-AUDIT-20261212.md``, matched by
   file path plus the line range each audit row cites.  A row's verdict
   (有主 / 无主 / 打架) seeds ``status`` and ``owner_note``; anything the audit
   does not cover is emitted as ``legacy_todo`` and stays visible.

The script is idempotent: entries are sorted by (path, symbol) and only the
block between the markers is rewritten.

Usage::

    python scripts/gen_limits_registry.py            # rewrite in place
    python scripts/gen_limits_registry.py --check    # exit 1 if stale
    python scripts/gen_limits_registry.py --audit PATH --no-audit
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "tests" / "limits_registry.py"
DEFAULT_AUDIT = Path("D:/dsh-pet-4.5/scratch-recover/THRESHOLD-AUDIT-20261212.md")

BEGIN = "# BEGIN GENERATED ENTRIES"
END = "# END GENERATED ENTRIES"

ID_RE = re.compile(r"^[A-C]\d+[a-z]?$")
LOC_RE = re.compile(r"(?P<path>[A-Za-z0-9_./\\-]+\.(?:py|rs))(?P<lines>(?::\d+(?:-\d+)?(?:,\d+)*)?)")


def load_scan_module():
    spec = importlib.util.spec_from_file_location("limits_registry_gen", REGISTRY_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _one_line(text: str) -> str:
    return " ".join(text.split())


def parse_locations(cell: str) -> list[tuple[str, list[tuple[int, int]]]]:
    """Return [(path, [(start, end), ...]), ...] from an audit location cell."""
    found: list[tuple[str, list[tuple[int, int]]]] = []
    for m in LOC_RE.finditer(cell):
        path = m.group("path").replace("\\", "/").lstrip("./")
        spans: list[tuple[int, int]] = []
        for part in m.group("lines").lstrip(":").split(","):
            if not part:
                continue
            if "-" in part:
                lo, hi = part.split("-", 1)
                spans.append((int(lo), int(hi)))
            else:
                spans.append((int(part), int(part)))
        if spans:
            found.append((path, spans))
    return found


def parse_audit(path: Path) -> list[dict]:
    """Parse the markdown tables; ignore rows whose id is not A/B/C numbered."""
    rows: list[dict] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in raw.strip().strip("|").split("|")]
        if len(cells) < 4 or not ID_RE.match(cells[0]):
            continue
        row_id = cells[0]
        locations = parse_locations(cells[1])
        if not locations:
            continue
        if len(cells) >= 8:
            verdict = cells[-1]
            reason = cells[-2]
        else:
            verdict = "无主"
            reason = cells[2]
        ok = "有主" in verdict and "无主" not in verdict and "打架" not in verdict
        rows.append({"id": row_id, "locations": locations, "ok": ok, "reason": reason})
    return rows


def find_row(rows: list[dict], hit) -> dict | None:
    # Prefer the longest matching path; among equally specific paths, the
    # narrowest cited span wins, because audit section 4.2 re-lists individual
    # numbers inside a broader row (A18/A18b).
    matches: list[tuple[int, int, dict]] = []
    for row in rows:
        for path, spans in row["locations"]:
            if not hit.path.endswith(path):
                continue
            for lo, hi in spans:
                if lo <= hit.line <= hi:
                    matches.append((len(path), -(hi - lo), row))
    if not matches:
        return None
    best = max((length, narrow) for length, narrow, _ in matches)
    rows_at_best = {
        row["id"]: row for length, narrow, row in matches if (length, narrow) == best
    }
    if len(rows_at_best) != 1:
        return None
    return next(iter(rows_at_best.values()))


def build_entries(hits, rows: list[dict]) -> list[dict]:
    by_key: dict[tuple[str, str], list] = {}
    for hit in hits:
        by_key.setdefault(hit.key, []).append(hit)

    entries: list[dict] = []
    for (path, symbol), group in sorted(by_key.items()):
        first = group[0]
        values = sorted({h.value for h in group})
        value = values[0] if len(values) == 1 else " | ".join(values)
        row = find_row(rows, first) if rows else None
        if row is None:
            kind = "fixed"
            status = "legacy_todo"
            note = f"未审计（{first.rule}）：待补依据/来源；审计文档未覆盖或行号已漂移"
        else:
            kind = "fixed"
            status = "ok" if row["ok"] else "legacy_todo"
            prefix = "有主" if row["ok"] else "未决"
            note = _one_line(f"{row['id']} {prefix}：{row['reason']}")
        entries.append(
            {
                "id": f"{path}::{symbol}",
                "path": path,
                "symbol_or_literal": symbol,
                "value": value,
                "kind": kind,
                "owner_note": note,
                "status": status,
            }
        )
    return entries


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
    parser.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--no-audit", action="store_true", help="emit every entry as unaudited")
    parser.add_argument("--check", action="store_true", help="do not write; exit 1 when stale")
    args = parser.parse_args(argv)

    if not args.no_audit and not args.audit.is_file():
        print(f"audit not found: {args.audit} (pass --audit PATH or --no-audit)", file=sys.stderr)
        return 2

    module = load_scan_module()
    rows = [] if args.no_audit else parse_audit(args.audit)
    hits = module.scan_all(REPO_ROOT)
    entries = build_entries(hits, rows)
    problems = module.validate_entries(entries)
    if problems:
        print("registry schema problems:", *problems[:10], sep="\n  ")
        return 2

    block = render_block(entries)
    source = REGISTRY_PATH.read_text(encoding="utf-8")
    updated = replace_block(source, block)
    legacy = sum(1 for e in entries if e["status"] == "legacy_todo")
    print(
        f"hits={len(hits)} entries={len(entries)} "
        f"ok={len(entries) - legacy} legacy_todo={legacy} audit_rows={len(rows)}"
    )
    if args.check:
        if updated != source:
            print("registry is stale; run scripts/gen_limits_registry.py")
            return 1
        return 0
    if updated != source:
        REGISTRY_PATH.write_text(updated, encoding="utf-8")
        print(f"wrote {REGISTRY_PATH}")
    else:
        print("unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
