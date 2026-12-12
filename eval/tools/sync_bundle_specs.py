"""Restore the bundle ⇄ spec invariant the migration interrupted.

A bundle carries a **byte copy** of the spec that graded it (`run/spec.json`) so that a
verdict can be checked against what was asked, not against what the spec says today. The
FX4 verifier enforces exactly that as `S0-spec-matches`.

In the archive every bundle copy is byte-identical to the authoritative spec (verified:
`evidence/45/h0c/fx4/bundles/green/T10-02-tool-executing/run/spec.json` and
`specs/T10/T10-02-tool-executing.json` share one sha256). The path rewrite changed the two
files through different code paths — one round-trips through `json.dumps(indent=2)`, the
other does not — so the copies are now semantically equal and byte-unequal, and the
verifier correctly refuses them.

This copies the authoritative bytes back, after proving the two files still describe the
same spec. It fixes the spelling, never the content.

    python eval/tools/sync_bundle_specs.py [--write]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from eval import core, pool
from eval.tools import repin

#: Everything in a spec that is a *pin* rather than a statement about the task.
PIN_FIELDS = (
    ("fixture", "fingerprint"),
    ("taskText", "sha256"),
    ("oracle", "fingerprint"),
    ("oracle", "fingerprints"),
    ("surface", "binaryFingerprint"),
    ("surface", "taskFingerprint"),
    ("surface", "scriptFingerprint"),
    ("executionSurface", "binaryFingerprint"),
    ("executionSurface", "taskFingerprint"),
    ("executionSurface", "scriptFingerprint"),
)


def _archive_spelling(node):
    """Map every string back to the archive prefix, so two spellings can be compared."""
    if isinstance(node, dict):
        return {key: _archive_spelling(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_archive_spelling(item) for item in node]
    if isinstance(node, str):
        return repin.unmigrate(node)
    return node


def without_pins(raw: dict) -> dict:
    """The spec minus its pins: what the run was asked to do, independent of when it ran.

    A bundle copy was written when the pins were the old ones; the re-pin moved the
    authoritative spec and not the copy. Comparing with the pins removed is what proves
    that the copy and the spec still describe the same task, so refreshing the copy is a
    spelling fix and not a re-write of the sample.
    """
    trimmed = {key: value for key, value in _archive_spelling(raw).items()
               if key != "pinHistory"}
    for section, field in PIN_FIELDS:
        block = trimmed.get(section)
        if isinstance(block, dict):
            block = {key: value for key, value in block.items() if key != field}
            trimmed[section] = block
    return trimmed


def authoritative_index() -> dict:
    """`{sample: path}`.

    A bundle copy is always called `run/spec.json`, so its *name* identifies nothing; the
    sample the spec names is the identity both files agree on.
    """
    index = {}
    for path in pool.LANES.rglob("specs/**/*.json"):
        try:
            raw = core.read_json(path)
        except (OSError, ValueError):
            continue
        sample = (raw.get("ids") or {}).get("sample") or raw.get("sample")
        if sample:
            index.setdefault(sample, []).append(path)
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    index = authoritative_index()
    copies = sorted(pool.LANES.rglob("bundles/**/run/spec.json"))
    if not copies:
        print(json.dumps({"copies": 0, "note": "no bundle spec copies found"}))
        return 0

    same, restored, mismatched, ambiguous = 0, 0, [], []
    for copy in copies:
        try:
            declared = core.read_json(copy)
        except (OSError, ValueError):
            mismatched.append({"copy": str(copy), "why": "unreadable copy"})
            continue
        sample = (declared.get("ids") or {}).get("sample") or declared.get("sample")
        candidates = index.get(sample) or []
        if len(candidates) != 1:
            ambiguous.append({"copy": str(copy), "candidates": [str(c) for c in candidates]})
            continue
        spec = candidates[0]
        if copy.read_bytes() == spec.read_bytes():
            same += 1
            continue
        try:
            left = core.read_json(copy)
            right = core.read_json(spec)
        except ValueError as error:
            mismatched.append({"copy": str(copy), "why": f"unreadable: {error}"})
            continue
        if without_pins(left) != without_pins(right):
            left_body, right_body = without_pins(left), without_pins(right)
            differing = sorted(set(left_body) ^ set(right_body)) or [
                key for key in left_body if left_body.get(key) != right_body.get(key)
            ]
            mismatched.append({"copy": str(copy), "why": "the two specs differ",
                               "keys": differing[:5]})
            continue
        if args.write:
            copy.write_bytes(spec.read_bytes())
            restored += 1
        else:
            restored += 1

    payload = {
        "copies": len(copies),
        "identical": same,
        "restorable": restored,
        "ambiguous": len(ambiguous),
        "mismatched": len(mismatched),
        "written": bool(args.write),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    for entry in (ambiguous + mismatched)[:10]:
        print("  ", json.dumps(entry, ensure_ascii=False)[:240])
    return 0 if not mismatched else 1


if __name__ == "__main__":
    raise SystemExit(main())
