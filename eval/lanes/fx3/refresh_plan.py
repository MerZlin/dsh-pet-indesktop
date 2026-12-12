"""Regenerate `plan.json` from the specs and the binary that are on disk right now.

    python refresh_plan.py             # rewrite plan.json, print what moved
    python refresh_plan.py --check     # write nothing; exit 1 if the plan is out of date

This is the plan's generation entry. It exists because the plan was hand-maintained by
accident: `fixturegen/make_specs.py` wrote it once, and after that every rebuilt binary
left the file stating the previous build's digest (2026-11-18: the plan said `b69df70b…`,
the 11-16 build, while the specs pinned `9325d425…`). A reader cannot tell a stale plan
from a fresh one by looking at it, so the fix is to make "generate it" the cheap action and
"check it" a command that can gate a batch.

There is nothing here that re-pins a spec. The binary digest is recorded, never enforced:
what gates a run is each spec's own `binaryFingerprint`, and moving that is a separate,
deliberate step (`eval/tools/repin.py`).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fx3_plan  # noqa: E402


def _changed_keys(before: dict, after: dict) -> list:
    """Which top-level fields the regeneration would move.

    `generatedAt` is excluded: it is the time of generation, not a fact about the tree, so
    counting it would make `--check` red forever and teach everyone to ignore it.
    """
    keys = sorted((set(before) | set(after)) - {"generatedAt"})
    return [key for key in keys if before.get(key) != after.get(key)]


def main() -> int:
    parser = argparse.ArgumentParser(description="regenerate or check fx3/plan.json")
    parser.add_argument("--plan", default=str(fx3_plan.PLAN))
    parser.add_argument("--specs", default=str(fx3_plan.SPECS))
    parser.add_argument("--harness", default=None,
                        help="default: what the plan declares, else the shipped build")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 when the plan does not describe the tree")
    args = parser.parse_args()

    plan_path, spec_dir = Path(args.plan), Path(args.specs)
    before = fx3_plan.read(plan_path)
    after = fx3_plan.build(spec_dir, harness=args.harness)
    changed = _changed_keys(before, after)
    payload = {"plan": str(plan_path),
               "harnessBinary": after["harnessBinary"],
               "harnessSha256": after["harnessSha256"],
               "samples": len(after["specs"]),
               "changed": changed}
    if args.check:
        drift = fx3_plan.drift(before, spec_dir, harness=args.harness)
        payload["drift"] = drift
        payload["upToDate"] = not changed
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        if changed:
            print(f"refresh_plan: {plan_path.name} does not describe this tree "
                  f"(changed: {', '.join(changed)}); run `python refresh_plan.py`",
                  file=sys.stderr)
        return 0 if not changed else 1

    fx3_plan.write(plan_path, spec_dir, harness=args.harness)
    payload["written"] = True
    payload["driftBefore"] = fx3_plan.drift(before, spec_dir, harness=args.harness)
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
