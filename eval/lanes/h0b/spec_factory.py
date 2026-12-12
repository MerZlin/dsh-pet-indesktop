"""Shared spec plumbing: the pin-reading `cell()` builder and where specs live.

Split out of `make_specs.py` so the per-group generators (RG/EV, CAP, X, LU) can each
live in their own module without any of them owning the others' facts.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
#: The lane ships no package and is started from its own directory as often as from the repo
#: root, so `eval` is reached the way `h0b_core._eval_module` reaches it: the repo root goes
#: on the path once, and the archive root is then `eval.pool`'s, not a second derivation.
if str(HERE.parents[2]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[2]))

import h0b_core as core  # noqa: E402
from eval import pool  # noqa: E402

#: The build this lane's specs pin: the slot as the tree spells it. `PET_HARNESS_BIN`
#: redirects the slot at *read* time (`core.harness_binary` / `core.pin_source`), never
#: here -- a builder that wrote the resolved path would re-spell every binary pin the
#: moment somebody regenerated specs under a redirected entry.
HARNESS = core.harness_slot()

#: The fixtures, seeds and verifiers these specs hash live in the evidence archive *beside*
#: the checkout (`dsh-pet-4.5/worktrees/harness-4.5` -> `dsh-pet-4.5/evidence/45`). That
#: anchor clears the `worktrees/` level, and it lives in `eval/pool.py` so this builder and
#: the lanes that only need one file out of the archive cannot drift apart. It used to be
#: spelled as a literal here, so every fingerprint below described one machine's checkout
#: instead of the tree the pin names.
E45 = pool.ARCHIVE_ROOT
VENV = E45 / "r0-runtime" / "venv" / "Scripts" / "python.exe"
SPECS = HERE / "specs"
PY = str(VENV if VENV.is_file() else sys.executable)


def disk_ledger(spec: dict) -> list:
    """The `pinHistory` the spec on disk already carries, if there is one.

    That field is `eval/tools/repin.py`'s ledger, not the builder's: it records every pin
    move and the proof that made the move legitimate. A generator that re-emitted it from
    its own literals -- or dropped it because it never spelled the key -- would erase the
    only evidence that a moved pin was allowed to move, and the specs would then read as
    if the current digests had always been there. Reading it back from the file is the
    one place the ledger can come from without a second source of truth.
    """
    path = SPECS / spec["ids"]["scenario"] / f"{spec['ids']['sample']}.json"
    if not path.is_file():
        return []
    try:
        ledger = json.loads(path.read_text(encoding="utf-8")).get("pinHistory")
    except (OSError, ValueError):
        return []
    return ledger if isinstance(ledger, list) else []


def disk_binary_pin(scenario: str, sample: str) -> dict:
    """The binary pin the spec on disk already carries, when it carries both halves.

    `surface.binary` and `surface.binaryFingerprint` belong to `eval/tools/repin.py`: it
    adopts a new build *and* records the move in `pinHistory`, so it is the only writer
    allowed to change them. Reading them back is what keeps a regenerated spec from
    adopting a build nobody re-pinned -- the resolver follows `PET_HARNESS_BIN`, so a
    builder that asked it unconditionally would re-spell every pin the moment the entry
    named a path outside `target/debug`.
    """
    path = SPECS / scenario / f"{sample}.json"
    if not path.is_file():
        return {}
    try:
        surface = json.loads(path.read_text(encoding="utf-8")).get("surface") or {}
    except (OSError, ValueError):
        return {}
    if not surface.get("binary") or not surface.get("binaryFingerprint"):
        return {}
    return {"binary": surface["binary"],
            "binaryFingerprint": surface["binaryFingerprint"]}


def _binary_pin(declared, scenario: str, sample: str) -> dict:
    """`{binary, binaryFingerprint}` for a harness-run cell, or `{}` with no build there."""
    if declared:
        path = Path(str(declared))
        return ({"binary": str(path), "binaryFingerprint": core.tree_fingerprint(path)}
                if path.is_file() else {})
    pinned = disk_binary_pin(scenario, sample)
    if pinned:
        return pinned
    # Never pinned before: there is nothing to inherit, so the resolver answers.
    path = core.harness_binary()
    return ({"binary": str(path), "binaryFingerprint": core.tree_fingerprint(path)}
            if path.is_file() else {})


def cell(scenario: str, sample: str, *, fixture: Path, oracle: Path,
         kind: str, criteria: list, allowed: list, inputs: list,
         budgets: dict, terminal: dict, surface: dict, prepare: dict | None = None,
         fake_turns: list | None = None, retained=("H0-B-core",), attempt="attempt-1",
         oracle_kind: str = "dir", fixture_kind: str = "dir") -> dict:
    """One cell: fixture and oracle hashed from disk now, the binary pin inherited or resolved."""
    surface = dict(surface)
    if surface.get("kind") == "harness-run" and "binaryFingerprint" not in surface:
        surface.update(_binary_pin(surface.get("binary"), scenario, sample))
    spec = {
        "specVersion": core.SPEC_VERSION,
        "ids": {"scenario": scenario, "sample": sample, "attempt": attempt},
        "fixture": {
            "source": str(fixture),
            "kind": fixture_kind,
            "fingerprint": core.fingerprint_of(fixture, kind=fixture_kind),
        },
        "oracle": {
            "kind": oracle_kind,
            "source": str(oracle),
            "fingerprint": core.fingerprint_of(oracle, kind=oracle_kind),
        },
        "surface": surface,
        "allowedPaths": allowed,
        "boundaries": {"inputs": inputs, "mustStayIdentical": inputs},
        "budgets": budgets,
        "terminalExpectations": terminal,
        "criteria": criteria,
        "retainedSet": list(retained),
    }
    if prepare:
        spec["prepare"] = prepare
    if fake_turns:
        spec["fakeTurns"] = fake_turns
    ledger = disk_ledger(spec)
    if ledger:
        spec["pinHistory"] = ledger
    return spec


def write_spec(spec: dict) -> Path:
    path = SPECS / spec["ids"]["scenario"] / f"{spec['ids']['sample']}.json"
    core.write_json(path, spec)
    return path


def json_text(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)
