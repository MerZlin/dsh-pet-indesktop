"""Re-pin the T08 specs to the fixture tree on disk, and nothing else.

`fixturegen/make_specs.py` re-pins *everything*, including the harness binary. This script
exists because those are two different decisions:

* the fixture changed on purpose (`T08-S2/S3/F1` gained the answer-shape block their
  verifier always required), so `fixture.fingerprint` and `taskText.sha256` must move;
* the harness binary is rebuilt by whoever is working on the Rust tree, and re-pinning it
  is a separate, explicit act that has to record the old and the new digest (the README's
  §3 rule). Silently taking the current binary would make this lane publish a pin for a
  build it did not make.

So: fixture and task text are re-pinned here; a binary that does not match its pin is
reported and left alone.

    python fixturegen/repin_fixtures.py            # report only
    python fixturegen/repin_fixtures.py --write    # write the two pins
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE.parent
sys.path.insert(0, str(FX3 / "lib"))

import util  # noqa: E402

SPECS = FX3 / "specs"


def rows() -> list:
    found = []
    for path in sorted(SPECS.glob("T08/*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        fixture = Path(raw["fixture"]["source"])
        task = Path(raw["taskText"]["path"])
        # Through `pin_source`, so a spec that names the slot is re-read where the runner
        # would spawn it: hashing the declared path verbatim reported every spec stale on a
        # tree whose `PET_HARNESS_BIN` was set, which is the half-follow this exists to end.
        binary = util.pin_source(raw["executionSurface"]["binary"])
        found.append({
            "spec": path,
            "raw": raw,
            "fixturePinned": raw["fixture"].get("fingerprint"),
            "fixtureActual": util.tree_fingerprint(fixture),
            "taskPinned": raw["taskText"].get("sha256"),
            "taskActual": util.sha256_file(task),
            "binaryPinned": raw["executionSurface"].get("binaryFingerprint"),
            "binaryActual": util.identity(binary)["harnessSha256"],
        })
    return found


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    changes = 0
    binary_stale = []
    for row in rows():
        fixture_moved = row["fixturePinned"] != row["fixtureActual"]
        task_moved = row["taskPinned"] != row["taskActual"]
        if not util.matches(row["binaryPinned"], row["binaryActual"]):
            binary_stale.append((row["spec"].name, row["binaryPinned"], row["binaryActual"]))
        if not (fixture_moved or task_moved):
            continue
        changes += 1
        print(f"{row['spec'].name}:")
        if fixture_moved:
            print(f"  fixture  {row['fixturePinned']} -> {row['fixtureActual']}")
        if task_moved:
            print(f"  taskText {row['taskPinned']} -> {row['taskActual']}")
        if args.write:
            raw = row["raw"]
            raw["fixture"]["fingerprint"] = row["fixtureActual"]
            raw["taskText"]["sha256"] = row["taskActual"]
            row["spec"].write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
    if binary_stale:
        print("\nharness binary does not match its pin (NOT re-pinned here):")
        for name, pinned, actual in binary_stale:
            print(f"  {name}: pinned {pinned} actual {actual}")
        print("  a rebuilt binary is re-pinned explicitly, with the old and the new digest "
              "recorded; this script only moves fixture and task-text pins")
    print(json.dumps({"specs": len(rows()), "repinned": changes, "binaryStale": len(binary_stale),
                      "wrote": bool(args.write)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
