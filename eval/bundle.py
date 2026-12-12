"""Run bundles: what a verdict is attached to.

A verdict without the spec that produced it is an opinion. A bundle therefore carries a
byte copy of the spec next to the result (`run/spec.json`), plus the identity of the
things that graded it — the runner, the Python, the harness binary and its digest — so a
later reader can tell whether a green was earned by the same machinery that is on disk now.

Bundles are also the read-only door to history: `import_legacy` turns an evidence
scoreboard into the same shape without rewriting a byte of it. Old runs stay where they
were written; they simply become comparable.
"""
from __future__ import annotations

import datetime
import shutil
import sys
from pathlib import Path

from . import core, harness_identity, verify

BUNDLE_VERSION = "eval-bundle-1"

#: Files a bundle directory must hold for `verify` to accept it.
REQUIRED_FILES = ("manifest.json", "result.json")


def _now() -> str:
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def identity() -> dict:
    """Who is grading. Recorded so "the same run" is a claim with a subject."""
    harness = harness_identity.identity()
    payload = {
        "runner": "eval/runner.py",
        "bundleVersion": BUNDLE_VERSION,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "harnessBinary": harness["harnessBinary"],
        "harnessBinaryDigest": harness["harnessSha256"] or "absent",
    }
    return payload


def write(run_dir, *, suite: dict, spec_paths, result: dict, notes=None) -> Path:
    """Write a bundle: the result, the spec copies, and the identity of the judge."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    specs_dir = run_dir / "specs"
    specs_dir.mkdir(exist_ok=True)
    copies = []
    for path in spec_paths:
        path = Path(path)
        if not path.is_file():
            continue
        target = specs_dir / path.name
        shutil.copy2(path, target)
        copies.append({"name": path.name, "origin": str(path),
                       "digest": core.sha256_file(path),
                       "copyDigest": core.sha256_file(target)})
    manifest = {
        "bundleVersion": BUNDLE_VERSION,
        "writtenAt": _now(),
        "suiteId": suite.get("suiteId"),
        "level": suite.get("level"),
        "pinVersion": suite.get("pinVersion"),
        "identity": identity(),
        "specCopies": copies,
        "notes": notes or [],
    }
    core.write_json(run_dir / "manifest.json", manifest)
    core.write_json(run_dir / "result.json", result)
    return run_dir


def verify_bundle(run_dir) -> tuple:
    """`(ok, problems)` for one bundle on disk."""
    run_dir = Path(run_dir)
    problems = []
    for name in REQUIRED_FILES:
        if not (run_dir / name).is_file():
            problems.append(f"missing {name}")
    if problems:
        return False, problems
    manifest = core.read_json(run_dir / "manifest.json")
    if manifest.get("bundleVersion") != BUNDLE_VERSION:
        problems.append(f"bundleVersion {manifest.get('bundleVersion')!r} is not {BUNDLE_VERSION!r}")
    for entry in manifest.get("specCopies") or []:
        target = run_dir / "specs" / entry["name"]
        if not target.is_file():
            problems.append(f"spec copy {entry['name']} is missing")
            continue
        actual = core.sha256_file(target)
        if actual != entry["digest"]:
            problems.append(
                f"spec copy {entry['name']} is {actual}, the spec it copies is {entry['digest']}"
            )
    result = core.read_json(run_dir / "result.json")
    summary = verify.summarize(result.get("cells") or [], planned=result.get("planned"))
    if result.get("summary") and result["summary"].get("planned") != summary["planned"]:
        problems.append("result.json summary disagrees with its own cells about planned")
    return not problems, problems


def import_legacy(scoreboard_path) -> dict:
    """Read an evidence scoreboard as a run bundle, without touching the file.

    The historical scoreboards are the only record of what the gates found before this
    tool existed, and one of them is the reference a re-run is compared against. They are
    read here, never rewritten, and never migrated: `evidence/45` stays the archive.
    """
    scoreboard_path = Path(scoreboard_path)
    raw = core.read_json(scoreboard_path)
    cells = []
    for item in raw.get("cells") or []:
        ids = item.get("ids") or {}
        cell = {
            "cellId": f"{item.get('scenario')}/{item.get('sample')}"
                      f"@{item.get('attempt', 'attempt-1')}",
            "scenario": item.get("scenario") or ids.get("scenario"),
            "sample": item.get("sample") or ids.get("sample"),
            "attempt": item.get("attempt") or ids.get("attempt") or "attempt-1",
            "status": item.get("status"),
        }
        for key in ("failedCriteria", "reason", "exitCode", "terminalState", "modelCalls"):
            if key in item:
                cell[key] = item[key]
        cells.append(cell)
    totals = raw.get("totals") or {}
    planned = int(totals.get("cells") or len(cells))
    return {
        "source": "legacy-scoreboard",
        "path": str(scoreboard_path),
        "suiteId": scoreboard_path.stem,
        "planned": planned,
        "cells": cells,
        "summary": verify.summarize(cells, planned=planned),
        "binaryFingerprint": raw.get("harnessBinaryFingerprint"),
        "realProviderCalls": totals.get("realProviderCalls"),
    }
