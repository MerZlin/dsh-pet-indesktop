"""Undo a recorded re-pin, straight from `eval/PIN-HISTORY.json`.

The re-pin batch is the one judgement call in the migration that is not a proof: a build
output was rebuilt, so its bytes moved, so every pin that held its digest was moved onto
the new build. That is legitimate only as an *explicit, reversible* decision, and
"reversible" has to mean something a reader can run. This is that something.

    python eval/tools/unpin.py                          # report; write nothing
    python eval/tools/unpin.py --kind binary-rebuild    # report one kind
    python eval/tools/unpin.py --write                  # put `old` back where `new` is

Four rules the tool follows instead of trusting the record:

* **It matches by value, not by label.** The field names a re-pin touches are the ones
  holding that digest (`fixture.fingerprint`, `surface.binaryFingerprint`, …), and the
  history's role label is what the tool that moved the pin called it. A revert that
  searched by label would rewrite whichever field the label happened to name.
* **One spec is read once.** The ledger used to hold one row per *site*, and this tool
  re-walked each spec once per row, so a three-site spec reported nine sites: 230 "sites
  to change" over a corpus that physically holds 108. A spec's sites are now counted where
  they physically sit, and the ledger's own coverage claim is cross-checked against them
  (`siteDrift`) instead of being summed.
* **Newest move first.** The moves a spec carries form a chain (`x → y → z`); reverting it
  in the order the ledger lists them would stop at `y`. Reverting `z → y` before `y → x`
  is what puts `x` back.
* **It never rewrites the move record, and it marks a revert once.** The `pinHistory`
  array inside each spec is the record of the move; reverting it would destroy the only
  evidence that the move happened. The ledger row gets `revertedAt`/`revertedBy` when it is
  reverted, and a second `--write` keeps the first revert's timestamp and writes nothing.

After a `--write`, `eval validate` is expected to go **red** for the reverted pins: the
binary on disk is the new build, and the spec would promise the old one. That is the honest
consequence, not a bug — the point of reverting is to say "unverified again", never to get
a green back.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from eval import core, pool
from eval.tools import pin_ledger

#: The tree this tool reverts. A module constant rather than a literal path so a test can
#: point it at a throwaway copy: reverting is destructive, and the only safe way to prove a
#: rollback works is to run it on bytes nobody ships.
ROOT = pool.EVAL_ROOT
HISTORY = ROOT / "PIN-HISTORY.json"

#: Kept as names on this module because they are what it does, not where they live: the
#: ledger contract owns them (`eval/tools/pin_ledger.py`), and a second copy here would be
#: a second spelling of "which keys are a move record".
RECORD_KEYS = pin_ledger.RECORD_KEYS
spellings = pin_ledger.spellings

TOOL = "eval/tools/unpin.py"


def walk_replace(node, old: str, new: str, trail: str = "") -> list:
    """Replace every spelling of `new` with the matching `old`, keeping the move record."""
    return pin_ledger.replace_values(node, old, new, trail=trail)


def _label(entry: dict) -> dict:
    """Which move, in the four fields a person checks: when, why, from, to."""
    return {"at": entry.get("at"), "kind": entry.get("kind"),
            "old": entry["old"], "new": entry["new"]}


def _key(entry: dict) -> tuple:
    return pin_ledger.move_id(entry)


def plan(entries, kinds, *, root=None) -> list:
    """One row per spec: the sites that still hold a recorded `new`, newest move first.

    `document` on each row is the spec as it would be written: mutated in memory, saved
    only under `--write`, so the report mode cannot touch a file.
    """
    root = Path(root) if root is not None else ROOT
    claimed = {}
    for entry in entries:
        if kinds and entry.get("kind") not in kinds:
            continue
        for spec_row in pin_ledger.coverage(entry):
            claimed.setdefault(spec_row["spec"], []).append((entry, spec_row))
    rows = []
    for spec in sorted(claimed):
        path = root / spec
        row = {"spec": spec, "path": str(path), "exists": path.is_file(), "document": None,
               "sites": [], "declared": [], "moves": [], "keys": [],
               "alreadyReverted": [], "drift": []}
        rows.append(row)
        if not row["exists"]:
            continue
        raw = core.read_json(path)
        row["document"] = raw
        for entry, spec_row in sorted(claimed[spec], key=lambda pair: pair[0].get("at") or "",
                                      reverse=True):
            roles = {site["path"]: site["what"] for site in spec_row.get("sites") or []
                     if site.get("path")}
            declared = sorted(roles)
            row["declared"].extend(declared)
            found = walk_replace(raw, entry["old"], entry["new"])
            if not found:
                row["alreadyReverted"].append(_label(entry))
                continue
            row["moves"].append(_label(entry))
            row["keys"].append(_key(entry))
            if declared and set(declared) != set(found):
                row["drift"].append(
                    f"{spec}: the ledger says this move landed in {declared}, the spec holds "
                    f"{sorted(found)}")
            for site in found:
                row["sites"].append({**_label(entry),
                                     "what": roles.get(site) or pin_ledger.role_of_path(site),
                                     "path": site})
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="revert recorded re-pins")
    parser.add_argument("--kind", action="append", default=None,
                        help="only this kind (binary-rebuild / path-prefix-only / "
                             "delegation-equivalent); repeatable")
    parser.add_argument("--write", action="store_true",
                        help="apply; without it nothing is written")
    args = parser.parse_args(argv)

    ledger = pin_ledger.load(HISTORY)
    entries = pin_ledger.fold(pin_ledger.moves(ledger), updated_at=ledger.get("updatedAt"),
                              root=ROOT)
    rows = plan(entries, args.kind)
    touched = [row for row in rows if row["sites"]]
    sites = [site for row in touched for site in row["sites"]]
    moved = {key for row in touched for key in row["keys"]}
    already = [_label(entry) for entry in entries
               if _key(entry) not in moved and (not args.kind or entry.get("kind") in args.kind)]
    missing = [row["spec"] for row in rows if not row["exists"]]
    drift = [message for row in rows for message in row["drift"]]
    # A move is only *reverted* once every spec it landed in has been: a spec that is gone
    # cannot be put back, and a mark on it would claim a rollback that did not happen.
    landed = {_key(entry): {row["spec"] for row in pin_ledger.coverage(entry)}
              for entry in entries}
    complete = {key for key in moved if not (landed.get(key, set()) & set(missing))}

    specs_written, marked, ledger_written = 0, 0, False
    if args.write:
        stamp = datetime.datetime.now().replace(microsecond=0).isoformat()
        for row in touched:
            core.write_json(row["path"], row["document"])
            specs_written += 1
        for entry in entries:
            if _key(entry) in complete and "revertedAt" not in entry:
                entry["revertedAt"] = stamp
                entry["revertedBy"] = TOOL
                marked += 1
        ledger_written = bool(marked) or entries != pin_ledger.moves(ledger)
        if ledger_written:
            ledger["entries"] = entries
            ledger["updatedAt"] = stamp
            pin_ledger.save(ledger, HISTORY)

    print(json.dumps({
        "written": bool(args.write),
        "kinds": args.kind or "all",
        "moves": len(entries),
        "movesToRevert": len(moved),
        "specsToChange": len(touched),
        "pinSitesToChange": len(sites),
        "pinSitesDeclared": sum(len(row["declared"]) for row in rows),
        "siteDrift": drift,
        "alreadyReverted": len(already),
        "specMissing": missing,
        "specsWritten": specs_written,
        "ledgerWritten": ledger_written,
        "revertedMarked": marked,
        "expectAfterWrite": ("eval validate turns RED for these pins: the binary on disk is "
                             "the new build and the spec would promise the old one"),
        "detail": [{"spec": row["spec"],
                    "sites": [site["path"] for site in row["sites"]],
                    "declared": sorted(set(row["declared"]))}
                   for row in touched][:20],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
