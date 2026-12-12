"""Write the FX4 specs, or check that the ones on disk are what this module builds.

`--check` is the discipline that keeps a spec from being edited by hand into something
that passes: the spec files are derived output, and a hand edit shows up here.

This lane lives in `h0c/fx4/` on purpose: `h0c/` is shared with the T01–T06 lanes, and
two lanes writing one `make_specs.py` is exactly how one lane's specs get quietly
replaced by another's. Everything FX4 owns -- core, fixtures, specs, verifiers,
bundles, evidence -- is under this directory and nowhere else.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "h0b"))

import fx_specs  # noqa: E402
import h0b_core as core  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="write the FX4 specs")
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    specs = fx_specs.all_specs()
    if arguments.check:
        problems = []
        expected = set()
        for spec in specs:
            path = fx_specs.SPECS / spec["ids"]["scenario"] / f"{spec['ids']['sample']}.json"
            expected.add(path)
            if not path.is_file():
                problems.append(f"absent: {path}")
                continue
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            if on_disk != spec:
                problems.append(f"differs from the builder: {path}")
        for path in sorted(fx_specs.SPECS.rglob("*.json")):
            if path not in expected:
                problems.append(f"not produced by the builder: {path}")
        for path in sorted(fx_specs.SPECS.rglob("*.json")):
            try:
                core.load_spec(path)
            except core.SpecError as error:
                problems.append(str(error))
        if problems:
            print("\n".join(problems))
            return 1
        print(f"specs match the builder: {len(specs)} file(s)")
        return 0
    written = fx_specs.write_all()
    for path in written:
        print(f"wrote {path.relative_to(HERE)}")
    totals = core.aggregate_cost(core.load_specs([str(path) for path in written]))
    print(json.dumps({"cells": totals["cells"],
                      "plannedModelCalls": totals["plannedModelCalls"],
                      "maxRequests": totals["maxRequests"],
                      "maxWallClockMs": totals["maxWallClockMs"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
