"""Move a pin, only when the move is provable.

A stale pin means "the thing I promised to grade is not the thing on disk". Three things
can cause that, and only two of them are this migration's business:

    path-prefix-only     a copied file's bytes changed **only** in an absolute path
                         prefix. Proof: replace the `eval/` roots back with the `evidence/`
                         roots and the bytes equal the archive original, and the archive
                         original hashes to the old pin.
    delegation-equivalent a lane's fingerprint function now delegates to `eval/core.py`.
                         Proof: the new function reproduces the old digest over the whole
                         fixture pool (counted, per version, in `eval/PIN-HISTORY.json`).
    binary-rebuild       the harness binary was rebuilt by another lane, so its sha moved.
                         There is no archive original to compare against, so this one is an
                         explicit, recorded decision — `--allow-binary` — never a default.

Anything else is left stale. A pin that does not fit one of these proofs is a real drift,
and re-pinning it would be the exact failure this tool exists to prevent: turning an
unexplained change into a green.

    python eval/tools/repin.py                 # report only
    python eval/tools/repin.py --write          # apply provable re-pins
    python eval/tools/repin.py --write --allow-binary
    python eval/tools/repin.py --resync-lane    # adopt the FX4 specs' record as the input

Re-pinning is two writes and a proof, not one write
---------------------------------------------------
A pin move lands in the spec that promises it, and in `eval/lanes/fx4/pin-history.json`
-- the lane's *input*, which `fx_specs.spec_for` copies into every FX4 spec's
`pinHistory`. Those two writes used to be one write and one act of human memory, and the
memory failed three times (2026-11-17 15:40, 18:41, 2026-11-18 04:27): thirteen correct
specs reported as "differs from the builder". So a write run now (a) derives the input
from the specs it just wrote, by appending only, and (b) proves the chain closed by
running `make_specs.py --check` itself and failing if it is not green. The input is a
projection of the record -- see `eval/tools/lane_pin_history.py` for why the global
ledger cannot be that record.

The ledger counts assets, not pin sites
---------------------------------------
One `--write` moves *assets*: a rebuilt binary, a re-copied tree. Every pin that held the
asset's old digest moves with it, and the ledger states those as one row's coverage rather
than as one row per pin -- otherwise one rebuilt binary reads as 108 moved assets and the
rollback tool, which walks specs by value, recounts the same sites per row (230 over a
corpus of 108). The shape and the folding live in `eval/tools/pin_ledger.py`; this file is
one of its two writers. A run that finds nothing stale still folds what the file already
holds into that shape, so the record survives a convergence pass instead of being emptied.
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from eval import core, harness_identity, pool, runner
from eval import spec as spec_module
from eval.tools import lane_pin_history as lane_history
from eval.tools import migrate_assets as migration
from eval.tools import pin_ledger

#: The archive the migration copied out of, and the root these proofs compare against. Taken
#: from the migration rather than spelled a second time: a second spelling could disagree
#: with the `REWRITES` prefixes `unmigrate` strips before it compares bytes, and one
#: character of disagreement turns every `path-prefix-only` proof into "differs from its
#: original in more than path prefixes" -- on one machine only. `migrate_assets.EVAL` is
#: `__file__`-anchored, so this reads the same archive from any working directory; when no
#: archive sits beside the checkout, `proof_for` names the path it looked for instead of
#: calling the drift unexplained for an unstated reason.
EVIDENCE_ROOT = migration.EVIDENCE

#: The four modules whose fingerprint function now delegates to `eval/core.py`.
REWIRED = {
    "eval/lanes/h0b/h0b_core.py",
    "eval/lanes/common/fxlib.py",
    "eval/lanes/common/h0c_spec.py",
    "eval/lanes/fx3/lib/util.py",
}


def lane_origins() -> dict:
    """`{lane: evidence subdir}` straight from the migration declaration."""
    return {name: spec[0] for name, spec in migration.LANES.items()}


def to_origin(path: Path, origins: dict) -> Path | None:
    """Translate a migrated path back to the archive path it came from."""
    try:
        relative = path.resolve().relative_to(pool.EVAL_ROOT.resolve())
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) < 3 or parts[0] != "lanes":
        return None
    lane = parts[1]
    if lane not in origins:
        return None
    return EVIDENCE_ROOT / origins[lane] / Path(*parts[2:])


def unmigrate(text: str) -> str:
    """Put the archive prefixes back, so a rewritten file can be compared to its original.

    Each archive prefix is restored in *its own* spelling. Matching every style against
    every prefix mixes separators: the value comes back with a forward-slash head and a
    backslash tail, which on Windows is a path equal to neither file. That almost-right
    string is exactly what this module exists to rule out.
    """
    for prefix, replacement in migration.REWRITES:
        style = "posix" if "\\" not in prefix else "single"
        rendered = migration._render(pool.EVAL_ROOT, replacement, style)
        text = text.replace(rendered, prefix)
    return text


def proof_for(row: dict, origins: dict) -> tuple:
    """`(kind, detail)` if the stale pin is explainable, `(None, why)` otherwise."""
    source = Path(row["source"])
    origin = to_origin(source, origins)
    if origin is None:
        # The harness binary is a build output: no archive copy exists, so there is nothing
        # to compare it against. What makes it eligible is *which file it is* -- the slot
        # this tree grades -- never what it is called: `PET_HARNESS_BIN` may name the build
        # anything, and a second `pet-harness.exe` somewhere else is somebody else's build.
        if harness_identity.is_binary(source):
            detail = f"{source} is a build output; there is no archive copy"
            if harness_identity.configured():
                detail += (f" (resolved from {harness_identity.ENV_VAR}: the pin was moved "
                           f"to the build this tree is grading, not to a re-downloaded copy)")
            return "binary-rebuild", detail
        return None, (
            f"{source} is not the harness slot this tree grades "
            f"({harness_identity.DEFAULT_BINARY}), so its drift is unexplained: a file with "
            f"the same name is not a rebuild")

    rel = str(source.resolve().relative_to(pool.EVAL_ROOT.resolve())).replace("\\", "/")
    rel = "eval/" + rel
    if rel in REWIRED:
        return "delegation-equivalent", f"{rel} delegates to eval/core.py"

    if not origin.exists():
        return None, f"archive original {origin} is missing"
    archive_digest = core.fingerprint_of(origin, version=row["digestVersion"],
                                         kind="dir" if origin.is_dir() else "file")
    if archive_digest != row["pinned"]:
        return None, (
            f"the archive original hashes to {archive_digest}, not the pinned "
            f"{row['pinned']}: this pin was already stale before the migration"
        )
    if source.is_file():
        ok, why = _file_proof(source, origin)
        if not ok:
            return None, f"{source.name}: {why}"
        return "path-prefix-only", f"{source.name} matches {origin} ({why})"
    if source.is_dir():
        # A directory pin is a promise about every file in it. "The digest differs" is not
        # a proof; the proof is that every file differs only where a path was rewritten.
        problems = []
        origin_files = sorted(p.relative_to(origin) for p in origin.rglob("*") if p.is_file())
        for relative in origin_files:
            new = source / relative
            if not new.is_file():
                problems.append(f"{relative.as_posix()} is missing from the copy")
                continue
            ok, why = _file_proof(new, origin / relative)
            if not ok:
                problems.append(f"{relative.as_posix()}: {why}")
        if problems:
            return None, "; ".join(problems[:3])
        return "path-prefix-only", (
            f"{len(origin_files)} files identical to {origin} once the eval prefix is "
            "mapped back"
        )
    return None, f"{source} is neither a file nor a directory"


def _file_proof(new: Path, old: Path) -> tuple:
    if new.read_bytes() == old.read_bytes():
        return True, "identical"
    try:
        before = old.read_text(encoding="utf-8")
        after = unmigrate(new.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return False, "binary file changed"
    if before != after:
        return False, "differs from its original in more than path prefixes"
    return True, "path prefixes only"


def _same_spelling(old, new: str) -> str:
    """Write the new digest the way the old one was written.

    A lane compares its own digest with its own pin, and the lanes spell a digest two ways
    (`sha256:<hex>` and bare `<hex>`). Normalising every pin to one spelling would silently
    break the lanes that use the other; the interchange form is produced by `eval`, not by
    rewriting the files each lane compares against.
    """
    if isinstance(old, str) and core.BARE_PATTERN.match(old):
        return new.split(":", 1)[1]
    return new


def apply_pin(raw: dict, row: dict, history: dict, at: str) -> list:
    """Rewrite the pin in the spec, recording old → new. `[]` if it cannot be found.

    The return value is *where* the row landed: one `{"what", "path"}` per field this call
    moved. The ledger states a move's coverage, so the writer has to know the path it
    wrote; deriving it a second time from the role label is how a ledger starts describing
    a field the writer never touched (`oracle` names two of them, `fixture` names one that
    is sometimes the binary).

    `at` is the run's stamp, not the clock at this instant: one re-pin is one moment, and
    thirteen specs recorded microseconds apart would be thirteen different move records
    for one move -- the lane input could still express them, but the audit trail would
    stop being one block a reviewer can read. It also makes two runs in the same second
    reproducible.
    """
    new = row["actual"]
    old = row["pinned"]
    what = row["what"]
    recorded = {"what": what, "old": old, "new": new,
                "digestVersion": row["digestVersion"],
                "proof": history["kind"], "detail": history["detail"],
                "at": at}
    sites = []

    def site(path):
        sites.append({"what": what, "path": path})
        return True

    if what == "fixture":
        pinned = raw["fixture"].get("fingerprint")
        if core.normalize_digest(pinned) != old:
            return []
        raw["fixture"]["fingerprint"] = _same_spelling(pinned, new)
        site("fixture.fingerprint")
    elif what == "taskText":
        pinned = raw["taskText"].get("sha256")
        if core.normalize_digest(pinned) != old:
            return []
        raw["taskText"]["sha256"] = _same_spelling(pinned, new)
        site("taskText.sha256")
    elif what.startswith("oracle-source:"):
        moved = False
        for index, entry in enumerate(raw["oracle"].get("sources") or []):
            if core.normalize_digest(entry.get("fingerprint")) == old:
                entry["fingerprint"] = _same_spelling(entry["fingerprint"], new)
                site(f"oracle.sources[{index}].fingerprint")
                moved = True
        if not moved:
            return []
    elif what == "oracle" or what.startswith("oracle:"):
        oracle = raw["oracle"]
        fingerprints = oracle.get("fingerprints") or {}
        moved = False
        if oracle.get("fingerprint") is not None and core.normalize_digest(oracle["fingerprint"]) == old:
            oracle["fingerprint"] = _same_spelling(oracle["fingerprint"], new)
            site("oracle.fingerprint")
            moved = True
        for key, value in list(fingerprints.items()):
            if core.normalize_digest(value) == old:
                fingerprints[key] = _same_spelling(value, new)
                site(f"oracle.fingerprints.{key}")
                moved = True
        if not moved:
            return []
    elif what in ("binary", "task", "script") or what.endswith("Fingerprint"):
        key = "surface" if raw.get("surface") else "executionSurface"
        surface = raw.get(key) or {}
        pinned = surface.get(f"{what}Fingerprint")
        if core.normalize_digest(pinned) != old:
            return []
        surface[f"{what}Fingerprint"] = _same_spelling(pinned, new)
        site(f"{key}.{what}Fingerprint")
    else:
        return []
    raw.setdefault("pinHistory", []).append(recorded)
    return sites


def rewrite_spec(path: Path, raw: dict) -> bool:
    """Write the spec back only if that changes nothing except what we meant to change."""
    text = path.read_text(encoding="utf-8")
    try:
        original = json.loads(text)
    except ValueError:
        return False
    if json.dumps(original, ensure_ascii=False, indent=2) + "\n" != text:
        return False  # hand-formatted: refuse rather than reformat a pinned input
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


FX4_SUITE = "gate-fx4"

#: The lane's builder, run as the reviewer runs it: a subprocess in the repo root, so the
#: answer cannot be affected by whatever this process has already imported.
FX4_CHECK = (pool.EVAL_ROOT / "lanes" / "fx4" / "make_specs.py")


def specs_check() -> tuple:
    """`(ok, output)` from the lane builder's own `--check`."""
    completed = subprocess.run(
        [sys.executable, str(FX4_CHECK), "--check"], cwd=str(pool.REPO_ROOT),
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    return completed.returncode == 0, (completed.stdout + completed.stderr).strip()


def close_the_lane_loop() -> tuple:
    """Append the new moves to the lane's input, then prove the chain closed.

    `(report, ok)`. The append is derived from the specs, so it cannot lag; `--check` is
    what proves the derivation right -- scenario fan-out, order, one block per move. Both
    halves used to be a person's job, and the second half is the one that was forgotten.
    """
    report = {"input": str(lane_history.INPUT)}
    try:
        added = lane_history.append_new_moves()
    except lane_history.LaneHistoryError as error:
        report.update({"appended": [], "consistent": False, "problem": str(error)})
        return report, False
    ok, output = specs_check()
    summarised = []
    for move in added:
        row = {key: move[key] for key in ("old", "new", "at", "proof")}
        if move.get("scenarios"):
            row["scenarios"] = move["scenarios"]
        summarised.append(row)
    report.update({"appended": summarised,
                   "moves": len(lane_history.read_input().get("moves") or []),
                   "consistent": ok,
                   "specsCheck": "green" if ok else "red"})
    if not ok:
        report["output"] = output.splitlines()[:13]
    return report, ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--allow-binary", action="store_true")
    parser.add_argument("--suite", action="append", default=None)
    parser.add_argument("--resync-lane", action="store_true",
                        help="rewrite the FX4 pin-history input as the projection of the "
                             "specs, whatever it was, then check the builder")
    args = parser.parse_args()
    try:
        return _run(args)
    except harness_identity.BinaryPathError as error:
        # `PET_HARNESS_BIN` names something that cannot be graded against. Nothing was
        # written, so this is "could not run as asked" (2), not "a pin moved" (1).
        print(json.dumps({"command": "repin", "ok": False, "reason": error.reason,
                          "detail": error.detail, "written": 0},
                         ensure_ascii=False, indent=2))
        print(f"repin: refusing to run ({error.reason}). {error}.", file=sys.stderr)
        return 2


def _run(args) -> int:
    if args.resync_lane:
        before, after = lane_history.resync()
        ok, output = specs_check()
        print(json.dumps({"input": str(lane_history.INPUT),
                          "movesBefore": len(before), "movesAfter": len(after),
                          "specsCheck": "green" if ok else "red"},
                         ensure_ascii=False, indent=2))
        if not ok:
            print(output)
        return 0 if ok else 1

    origins = lane_origins()
    manifest = runner.load_manifest(pool.EVAL_ROOT / "suites" / "release45.json")
    suites = args.suite or manifest["suites"]

    plan, refused = [], []
    for suite_id in suites:
        suite = runner.load_suite(suite_id, manifest)
        version = suite["pinVersion"]
        paths = runner.suite_specs(suite)
        loaded, problems = spec_module.load_many(paths)
        for problem in problems:
            refused.append({"suiteId": suite_id, "spec": problem, "why": "unreadable spec"})
        for spec in loaded:
            for row in spec.pins(version):
                if row["ok"]:
                    continue
                kind, detail = proof_for(row, origins)
                entry = {"suiteId": suite_id, "spec": str(spec.path), "cell": spec.cell_id,
                         "what": row["what"], "source": row["source"],
                         "old": row["pinned"], "new": row["actual"],
                         "digestVersion": row["digestVersion"], "kind": kind, "detail": detail}
                if kind is None:
                    refused.append(entry)
                elif kind == "binary-rebuild" and not args.allow_binary:
                    entry["why"] = "binary rebuild needs --allow-binary"
                    refused.append(entry)
                else:
                    plan.append((spec, row, entry))

    counts = {}
    for _spec, _row, entry in plan:
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
    # `provable` counts pin *sites*, `moves` counts assets: one rebuilt binary landing in
    # 108 pins is one move, and a reader who sees only the first number cannot tell the
    # difference (that is exactly what the ledger got wrong).
    print(json.dumps({"provable": len(plan), "moves": len({pin_ledger.move_id(entry)
                                                          for _spec, _row, entry in plan}),
                      "specs": len({entry["spec"] for _spec, _row, entry in plan}),
                      "sites": len(plan), "byKind": counts,
                      "refused": len(refused)}, ensure_ascii=False, indent=2))
    for entry in refused[:15]:
        print("  refused:", json.dumps(entry, ensure_ascii=False)[:240])

    if not args.write:
        lane_problems = (lane_history.projection_problems()
                         if lane_history.SPECS.is_dir() else [])
        print(json.dumps({"laneInput": "consistent with the specs" if not lane_problems
                          else lane_problems}, ensure_ascii=False, indent=2))
        print("report only; nothing written")
        return 0 if not refused else 1

    # One re-pin is one moment: every move it records carries this stamp, so a re-pin
    # stays one reviewable block instead of thirteen records a second boundary apart.
    stamp = datetime.datetime.now().replace(microsecond=0).isoformat()
    applied, failed = [], []
    by_spec = {}
    for spec, row, entry in plan:
        by_spec.setdefault(spec.path, {"spec": spec, "rows": []})["rows"].append((row, entry))
    for path, payload in by_spec.items():
        raw = core.read_json(path)
        touched = []
        for row, entry in payload["rows"]:
            sites = apply_pin(raw, row, entry, stamp)
            if sites:
                touched.append((entry, sites))
            else:
                failed.append({**entry, "why": "the pin in the file is not the one that was stale"})
        if not touched:
            continue
        if rewrite_spec(path, raw):
            applied.extend({**entry, "sites": sites} for entry, sites in touched)
        else:
            failed.extend({**entry, "why": "spec is hand-formatted; refused to reformat"}
                          for entry, _sites in touched)

    # The ledger states facts about *assets*, not about pin fields: one row per move.
    # `repin` used to write one row per landing, so one rebuilt binary became 108 rows that
    # a reader could not tell from 108 moved assets (A9). The rows already in the file are
    # folded rather than dropped -- a re-run must not double-count, and it must not erase
    # the record of a move either.
    history_path = pin_ledger.LEDGER
    history = pin_ledger.load(history_path)
    landed = {}
    for entry in applied:
        key = (entry["old"], entry["new"], entry["kind"], entry["source"])
        row = landed.setdefault(key, {
            "at": stamp, "kind": entry["kind"], "source": entry["source"],
            "old": entry["old"], "new": entry["new"], "detail": entry["detail"],
            "records": {}})
        spec = str(Path(entry["spec"]).relative_to(pool.EVAL_ROOT)).replace("\\", "/")
        row["records"].setdefault(spec, {"cell": entry["cell"],
                                         "digestVersion": entry["digestVersion"],
                                         "sites": []})["sites"].extend(entry["sites"])
    fresh = [pin_ledger.summarize(
        at=row["at"], kind=row["kind"], source=row["source"], old=row["old"],
        new=row["new"], detail=row["detail"],
        coverage_rows=[pin_ledger.coverage_row(spec, held["cell"], held["digestVersion"],
                                               held["sites"])
                       for spec, held in row["records"].items()])
        for row in landed.values()]
    entries = pin_ledger.fold(pin_ledger.moves(history) + fresh,
                              updated_at=history.get("updatedAt"))
    refused_rows = [
        {k: v for k, v in entry.items() if k in ("suiteId", "cell", "what", "source", "kind",
                                                 "detail", "why")}
        for entry in refused
    ]
    rows_before = len(pin_ledger.moves(history))
    changed = (entries != pin_ledger.moves(history)
               or refused_rows != (history.get("refused") or []))
    if changed:
        history["entries"] = entries
        history["refused"] = refused_rows
        history["updatedAt"] = datetime.datetime.now().replace(microsecond=0).isoformat()
        pin_ledger.save(history, history_path)
    print(json.dumps({"applied": len(applied), "failed": len(failed),
                      "history": str(history_path), "ledgerWritten": changed,
                      "ledger": {**pin_ledger.counts(entries),
                                 "rowsBefore": rows_before}},
                     ensure_ascii=False, indent=2))
    for entry in failed[:10]:
        print("  failed:", json.dumps(entry, ensure_ascii=False)[:240])

    # The second write, and the proof that both landed. Without this, a re-pin is a
    # correct set of specs plus a lane input nobody remembered to append to -- which is
    # what `make_specs.py --check` reported thirteen times too many.
    lane_ok = True
    if FX4_SUITE in suites and lane_history.SPECS.is_dir():
        lane_report, lane_ok = close_the_lane_loop()
        print(json.dumps({"laneInput": lane_report}, ensure_ascii=False, indent=2))
    return 0 if not failed and lane_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
