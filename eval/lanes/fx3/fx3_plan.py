"""`plan.json` is derived from what is on disk, never retyped.

What the plan says
------------------
    harnessBinary / harnessSha256   the binary this lane runs the samples against
    specs[]                         the spec files to run, in order, one row each
    totals                          the sum of every spec's own `budgets`

Why it is derived
-----------------
`plan.json` used to be written once, by `fixturegen/make_specs.py`, at the same moment it
wrote the specs. Nothing regenerated it afterwards, so every rebuild of the harness moved
the binary and left the plan stating the old digest: on 2026-11-18 it still said
`b69df70b…` (the 11-16 build) while the specs pinned `9325d425…`. A document that
disagrees with the tree is worse than no document, because a reader believes it.

So the plan has a generation entry (`../refresh_plan.py`), the fixture generator writes
through the same function, and `drift()` answers "is this plan still describing this
tree?" as a comparison rather than an opinion:

* **spec set** — the samples the plan lists vs the samples on disk. A plan that omits a
  sample makes the matrix smaller without saying so, so `selftest.py` refuses to run on
  one (see `spec_set_drifted`); this is the same rule `eval/runner.py` applies to a short
  cell matrix.
* **binary digest** — what the plan recorded vs the bytes of that file now. Hint only: a
  rebuilt binary is normal, and what actually gates a run is the specs' own
  `binaryFingerprint` pin, which refuses a moved oracle.
* **pinned binary** — the fingerprints the runnable specs carry vs the same bytes. This
  one explains *why* a matrix cannot go green, which the scoreboard should not have to be
  reverse-engineered to find.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE
sys.path.insert(0, str(FX3 / "lib"))
sys.path.insert(0, str(HERE.parents[2]))   # the repo root, for `eval.harness_identity`

import util  # noqa: E402
import spec as spec_module  # noqa: E402

from eval import harness_identity  # noqa: E402

SPECS = FX3 / "specs"
PLAN = FX3 / "plan.json"

#: The order a plan lists its rows: by scenario, then by sample, runnable before blocked.
SCENARIOS = ("T07", "T08")


def spec_paths(spec_dir: Path = SPECS) -> list:
    """Every spec file on disk, in plan order."""
    spec_dir = Path(spec_dir)
    found = []
    for scenario in SCENARIOS:
        directory = spec_dir / scenario
        if directory.is_dir():
            found.extend(sorted(directory.glob("*.json")))
    return found


def entry(path: Path) -> dict:
    """One plan row: what a reader needs to know without opening the spec."""
    raw = util.read_json(Path(path)) or {}
    row = {"spec": str(path), "sample": raw.get("sample")}
    if raw.get("blocked"):
        row["blocked"] = True
        return row
    row["capability"] = raw.get("capability")
    row["maxRequests"] = (raw.get("budgets") or {}).get("maxRequests")
    return row


def entries(spec_dir: Path = SPECS) -> list:
    """The plan's `specs` list: runnable rows in order, blocked rows last."""
    rows = [entry(path) for path in spec_paths(spec_dir)]
    return sorted(rows, key=lambda row: (bool(row.get("blocked")), row["spec"]))


def totals(spec_dir: Path = SPECS) -> dict:
    """Summed from the specs themselves, by the same judge that reads them for a run."""
    loaded = [spec_module.load(path) for path in spec_paths(spec_dir)]
    return spec_module.aggregate(loaded)


def build(spec_dir: Path = SPECS, *, harness=None, generated_at: str | None = None) -> dict:
    """The whole plan payload, as the file should read right now."""
    identity = harness_identity.identity(harness)
    return {
        "generatedAt": generated_at or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "harnessBinary": identity["harnessBinary"],
        "harnessSha256": identity["harnessSha256"],
        "specs": entries(spec_dir),
        "totals": totals(spec_dir),
    }


def write(plan_path: Path = PLAN, spec_dir: Path = SPECS, *, harness=None) -> dict:
    """Regenerate the plan file. Returns what was written."""
    payload = build(spec_dir, harness=harness)
    util.write_json(Path(plan_path), payload)
    return payload


def read(plan_path: Path = PLAN) -> dict:
    return util.read_json(Path(plan_path)) or {}


def _same_digest(left, right) -> bool:
    return harness_identity.matches(left, right)


def drift(plan: dict, spec_dir: Path = SPECS, *, harness=None) -> dict:
    """How the plan on disk differs from the tree it claims to describe.

    `consistent` is true only when the spec set, the totals and the binary digest all
    still hold. The parts are reported separately because they call for different
    actions: a moved binary is a rebuild to acknowledge, a changed spec set is a plan that
    no longer enumerates the matrix.
    """
    plan = plan or {}
    spec_dir = Path(spec_dir)
    identity = harness_identity.identity(plan.get("harnessBinary") or harness)
    declared_shas = plan.get("harnessSha256")
    binary_ok = _same_digest(declared_shas, identity["harnessSha256"])
    binary = {"declaredPath": plan.get("harnessBinary"),
              "declaredSha256": declared_shas,
              "actualPath": identity["harnessBinary"],
              "actualSha256": identity["harnessSha256"],
              "ok": binary_ok}
    if not binary_ok:
        binary["why"] = (
            "the plan's digest is not the bytes on disk"
            if identity["present"] else "the binary the plan names is not on disk")

    declared_samples = [row.get("sample") for row in plan.get("specs") or []]
    on_disk_samples = [row["sample"] for row in entries(spec_dir)]
    missing = sorted(set(on_disk_samples) - set(declared_samples))
    extra = sorted(set(declared_samples) - set(on_disk_samples))
    specs = {"declared": declared_samples, "onDisk": on_disk_samples,
             "missing": missing, "extra": extra, "ok": not missing and not extra}

    recomputed = totals(spec_dir)
    declared_totals = plan.get("totals") or {}
    changed = sorted(key for key in set(recomputed) | set(declared_totals)
                     if declared_totals.get(key) != recomputed.get(key))
    totals_row = {"declared": declared_totals, "recomputed": recomputed,
                  "changed": changed, "ok": not changed}

    pinned = set()
    for path in spec_paths(spec_dir):
        raw = util.read_json(path) or {}
        fingerprint = (raw.get("executionSurface") or {}).get("binaryFingerprint")
        if fingerprint and not raw.get("blocked"):
            pinned.add(fingerprint)
    pinned = sorted(pinned)
    pinned_ok = [value for value in pinned
                 if _same_digest(value, identity["harnessSha256"])]
    pinned_row = {"pinned": pinned, "actualSha256": identity["harnessSha256"],
                  "ok": bool(pinned) and len(pinned_ok) == len(pinned)}

    return {"consistent": binary_ok and specs["ok"] and totals_row["ok"],
            "binary": binary, "specs": specs, "totals": totals_row,
            "pinnedBinary": pinned_row}


def spec_set_drifted(plan_drift: dict) -> list:
    """The samples a plan and the tree disagree about, as sentences a human can act on."""
    specs = (plan_drift or {}).get("specs") or {}
    notes = [f"the plan does not list {name}, which is on disk" for name in specs.get("missing") or []]
    notes += [f"the plan lists {name}, which is not on disk" for name in specs.get("extra") or []]
    return notes
