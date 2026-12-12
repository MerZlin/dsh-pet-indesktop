"""Rebuild `eval/lanes/` from `evidence/45` in one go: copy, adapt, converge.

The three steps are not independent: the copy restores lane sources byte-for-byte (undoing
the two edits below), the adaptation fixes the depth the migration changed, and the
convergence points every lane's fingerprint at `eval/core.py`. Running them out of order, or
running only one, produces a tree that looks migrated and is not.

    python eval/tools/make_eval_tree.py           # copy + adapt + converge
    python eval/tools/make_eval_tree.py --check    # report what would be copied
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent


def step(name: str, args: list) -> int:
    print(f"--- {name} ---")
    completed = subprocess.run([sys.executable, str(TOOLS / name)] + args)
    return completed.returncode


def main() -> int:
    check = "--check" in sys.argv
    code = step("migrate_assets.py", ["--check"] if check else [])
    if code or check:
        return code
    for name in ("adapt_lane_paths.py", "rewire_core.py"):
        code = step(name, [])
        if code:
            return code
    for name in ("repin.py", "sync_bundle_specs.py"):
        code = step(name, ["--write", "--allow-binary"]
                    if name == "repin.py" else ["--write"])
        if code:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
