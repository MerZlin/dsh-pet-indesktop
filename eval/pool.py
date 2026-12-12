"""Where the migrated fixture pool lives, what counts as one, and where the two trees are.

The pool is derived from the migrated specs, not from a list someone maintains: a spec
that names a fixture is evidence that fixture is still used, and a fixture nobody names is
dead weight the report should notice.

The trees are the other half of that: a lane that needs the evidence archive or the product
checkout asks here instead of spelling one machine's absolute path. The archive sits
*beside* the checkout -- `<family>/worktrees/<worktree>` maps to `<family>/evidence/45` -- so
the anchor clears the `worktrees/` level. `<checkout>/evidence/45` is a different tree on
disk; pointing there grades the wrong directory, silently, which is the defect
`eval/tests/test_tree_paths_stay_derived.py` exists to keep out.
"""
from __future__ import annotations

from pathlib import Path

from . import core

EVAL_ROOT = Path(__file__).resolve().parent
REPO_ROOT = EVAL_ROOT.parent

#: The family the checkout sits in: `<family>/worktrees/<worktree>` and `<family>/evidence/45`.
FAMILY_ROOT = REPO_ROOT.parents[1]

#: The evidence archive, the one derivation every lane asks for. Beside the checkout, never
#: inside it -- see this module's docstring for what goes wrong if the anchor is short by one.
ARCHIVE_ROOT = FAMILY_ROOT / "evidence" / "45"

#: The interpreter the archived fixtures were built and are replayed with. A spec records this
#: path as its `python`, so the builder and the lanes that spawn a child must name one file,
#: not four spellings of the same subdirectory.
ARCHIVE_VENV = ARCHIVE_ROOT / "r0-runtime" / "venv" / "Scripts" / "python.exe"

LANES = EVAL_ROOT / "lanes"
SUITES = EVAL_ROOT / "suites"


def lane_roots() -> list:
    if not LANES.is_dir():
        return []
    return sorted(path for path in LANES.iterdir() if path.is_dir())


def spec_files() -> list:
    """Every spec JSON under `lanes/`, sorted, one per cell."""
    return sorted(LANES.rglob("specs/**/*.json")) if LANES.is_dir() else []


def fixture_trees() -> list:
    """Distinct existing fixture paths named by migrated specs."""
    seen = {}
    for path in spec_files():
        try:
            raw = core.read_json(path)
        except (OSError, ValueError):
            continue
        source = ((raw.get("fixture") or {}).get("source")) or raw.get("fixturePath")
        if not source:
            continue
        resolved = Path(source)
        if resolved.exists():
            seen[str(resolved)] = resolved
    return [seen[key] for key in sorted(seen)]
