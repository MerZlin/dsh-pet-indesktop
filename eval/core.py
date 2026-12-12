"""The single judge for eval assets: bytes, trees, pins.

Why one module
--------------
H0 grew four copies of "hash this tree": `h0b_core.tree_fingerprint`,
`h0c_spec.tree_fingerprint`, `fxlib.tree_digest` and `fx3/lib/util.tree_fingerprint`.
They disagree, so a pin written by one lane cannot be checked by the next, which is the
opposite of what a pin is for. This module is the only implementation. The historical
algorithms survive as *named, frozen versions* (`h0b-tree-0`, `fx3-tree-0`, …) that exist
so old evidence stays readable — not as alternative judges a new spec may pick from.

What a digest is
----------------
    sha256( join("\n", f"{relative_posix_path}\\0{sha256(row_bytes)}" for each file) )

Files are visited in ascending **UTF-8 byte order of the relative POSIX path**. That
ordering is the whole point: `sorted(root.rglob("*"))` sorts *path objects*, and on
Windows `PureWindowsPath` compares norm-case (case-insensitively, with backslashes), so
the same tree enumerated on Windows and on Linux produces two different digests. Measured
on this repo's own fixtures: 35 of 51 trees hash differently under the two collations, and
9 of 9 H0-C category fixtures do — every one of them because `TASK.md` sorts after `data/`
on Windows and before it everywhere else.

Build output is excluded (`__pycache__`, `target/`, `node_modules/`, …). Exclusion is
never silent: `exclusions()` reports what a digest refused to look at, and `eval validate`
prints that count, so "a fixture was edited under an excluded directory" is a visible
risk rather than an invisible one.

Versions
--------
A digest with no version is a number nobody can re-derive. Every pin is therefore stored
as `{digest, digestVersion}`, and `pin_record` refuses an unversioned pin.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

#: The one version new pins are written in.
DIGEST_VERSION = "eval-tree-1"

#: Frozen historical algorithms. Read-only: nothing new may be pinned in these.
LEGACY_VERSIONS = ("h0b-tree-0", "fx3-tree-0")

DIGEST_VERSIONS = (DIGEST_VERSION, *LEGACY_VERSIONS)

#: Collations a digest may use. `posix-bytes` is the canonical one; `windows-normcase`
#: exists only so the frozen Windows-era pins can be re-derived on any OS.
COLLATIONS = ("posix-bytes", "windows-normcase", "native-path")

#: Per-version algorithm. `rows` names the row format, `cruft` the exclusion profile.
_PROFILES = {
    "eval-tree-1": {"rows": "sha256-prefixed", "cruft": "union", "collation": "posix-bytes"},
    "h0b-tree-0": {"rows": "sha256-prefixed", "cruft": "h0b", "collation": "windows-normcase"},
    "fx3-tree-0": {"rows": "bare-hex", "cruft": "fx3", "collation": "posix-bytes"},
}

#: Directory names never hashed. `union` is every name any historical profile excluded:
#: a build directory a lane forgot to exclude would otherwise look like a fixture edit.
CRUFT_DIRS = {
    "union": ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
              "target", "node_modules", ".git"),
    "h0b": ("__pycache__",),
    "fx3": ("__pycache__", ".pytest_cache", ".git", "node_modules"),
}

#: File suffixes never hashed, per cruft profile.
CRUFT_SUFFIXES = {
    "union": (".pyc", ".pyo", ".rs.bk"),
    "h0b": (".pyc", ".pyo"),
    "fx3": (".pyc", ".pyo", ".rs.bk"),
}

PIN_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")

#: A bare 64-hex digest. Three of the migrated lanes wrote pins in this spelling
#: (`verify_t07.py` names a file by its hex), which is the same promise in a shorter form.
BARE_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class SpecError(ValueError):
    """An asset cannot be used as written. Never a verdict about the product."""


class UnknownDigestVersion(SpecError):
    """A pin names an algorithm this build does not have, so it cannot be verified."""


# ------------------------------------------------------------------ bytes and json
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + sha256_hex(data)


def sha256_file(path) -> str:
    """`sha256:<hex>` of one file. The spelling every pin uses."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, payload, *, default=None) -> Path:
    """One JSON document, one spelling: UTF-8, two-space indent, one trailing newline.

    `default` is handed to `json.dumps` unchanged, so omitting it is exactly
    `json.dumps(payload, ensure_ascii=False, indent=2)` -- a caller that needs to spell a
    `datetime` or a `Path` passes `default=str` instead of keeping a second serialiser.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=default) + "\n",
                    encoding="utf-8")
    return path


# ---------------------------------------------------------------------- enumeration
def profile_for(version: str) -> dict:
    if version not in _PROFILES:
        raise UnknownDigestVersion(
            f"digest version {version!r} is not one of {list(_PROFILES)}; a pin whose "
            "algorithm is unknown cannot be verified"
        )
    return _PROFILES[version]


def is_legacy(version: str) -> bool:
    return version in LEGACY_VERSIONS


def is_cruft(relative: str, cruft: str = "union") -> bool:
    parts = Path(relative).parts
    if any(part in CRUFT_DIRS[cruft] for part in parts):
        return True
    # `__pycache__` also holds `*.pyc`; the suffix list keeps a stray `.pyc` next to a
    # source file from moving the digest.
    return str(relative).endswith(CRUFT_SUFFIXES[cruft])


def collation_key(relative: str, collation: str):
    """The sort key for one relative path under one collation.

    `posix-bytes`   the relative POSIX path, compared as UTF-8 bytes. Platform-free.
    `windows-normcase` what `sorted(rglob("*"))` does on Windows: the path with
        backslashes, casefolded. The raw path breaks ties so the order is total; a tie
        means two paths differing only in case, which Windows ordering leaves to
        enumeration order and therefore cannot promise.
    `native-path`   whatever this machine's collation does. Kept for measuring the
        defect, never for producing a pin.
    """
    if collation == "posix-bytes":
        return relative.encode("utf-8")
    if collation == "windows-normcase":
        return (relative.replace("/", "\\").lower().encode("utf-8"), relative.encode("utf-8"))
    if collation == "native-path":
        return str(Path(relative))
    raise SpecError(f"unknown collation {collation!r}; have {list(COLLATIONS)}")


def walk(root, version: str = DIGEST_VERSION, collation: str | None = None) -> list:
    """Every hashed file under `root`, as sorted `(relative_posix, sha256:<hex>)` pairs."""
    profile = profile_for(version)
    collation = collation or profile["collation"]
    if collation not in COLLATIONS:
        raise SpecError(f"unknown collation {collation!r}; have {list(COLLATIONS)}")
    root = Path(root)
    found = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if is_cruft(relative, profile["cruft"]):
            continue
        found[relative] = path
    return [
        (relative, sha256_file(found[relative]))
        for relative in sorted(found, key=lambda name: collation_key(name, collation))
    ]


def row_map(root, version: str = DIGEST_VERSION, collation: str | None = None) -> dict:
    """`{relative_path: sha256:<hex>}` — the content a digest is taken over, order-free.

    Two versions that disagree here disagree about *bytes*. Two versions that agree here
    and disagree on the digest disagree only about ordering, which is a different and much
    smaller problem — and the one this codebase actually had.
    """
    return dict(walk(root, version, collation))


def rows(root, version: str = DIGEST_VERSION, collation: str | None = None) -> list:
    """The exact lines the digest is taken over. Exposed so tests can diff *content*."""
    profile = profile_for(version)
    out = []
    for relative, digest in walk(root, version, collation):
        if profile["rows"] == "sha256-prefixed":
            out.append(f"{relative}\0{digest}")
        elif profile["rows"] == "bare-hex":
            out.append(f"{relative}\0{digest.split(':', 1)[1]}")
        else:
            raise SpecError(f"unknown row format {profile['rows']!r}")
    return out


def exclusions(root, version: str = DIGEST_VERSION) -> list:
    """Paths the digest refused to look at. Reported, never silently dropped."""
    profile = profile_for(version)
    root = Path(root)
    skipped = []
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if is_cruft(relative, profile["cruft"]):
            skipped.append(relative)
    return sorted(skipped)


def tree_digest(root, version: str = DIGEST_VERSION, collation: str | None = None) -> str:
    """One digest over a tree, a file, or nothing at all.

    A file hashes as its own bytes (so a binary pin and a tree pin are the same kind of
    promise); a missing path hashes as `absent`, which never matches a pin because a pin
    is a `sha256:...` string.
    """
    profile_for(version)
    root = Path(root)
    if root.is_file():
        return sha256_file(root)
    if not root.is_dir():
        return "absent"
    return sha256_bytes("\n".join(rows(root, version, collation)).encode("utf-8"))


def fingerprint_of(source, *, version: str = DIGEST_VERSION, kind: str = "dir",
                   paths=None, collation: str | None = None) -> str:
    """A tree, a single file, or a named subset — the three shapes a spec pins."""
    source = Path(source)
    if paths:
        composed = [
            f"{name}\0{tree_digest(source / name, version, collation)}"
            for name in sorted(paths)
        ]
        return sha256_bytes("\n".join(composed).encode("utf-8"))
    if kind == "file":
        return sha256_file(source) if source.is_file() else "absent"
    return tree_digest(source, version, collation)


# --------------------------------------------------------------------------- pins
def normalize_digest(value) -> str:
    """`sha256:<hex>` from either spelling. Anything else comes back unchanged."""
    if isinstance(value, str) and BARE_PATTERN.match(value):
        return "sha256:" + value
    return value


def pin_record(digest, version) -> dict:
    """The interchange form of a pin: the digest plus the algorithm that produced it."""
    if not isinstance(digest, str) or not PIN_PATTERN.match(digest):
        raise SpecError(
            f"pin {digest!r} is not a sha256 digest; `absent` is not a fingerprint and "
            "neither is a bare hash nobody can re-derive"
        )
    if not isinstance(version, str) or not version:
        raise SpecError(
            f"pin {digest[:16]}… does not name a digestVersion; a digest whose algorithm "
            "is unnamed can only be checked by guessing"
        )
    profile_for(version)
    return {"digest": digest, "digestVersion": version}


def check_pin(pin: dict, actual: dict) -> tuple:
    """`(ok, why)` for one pin against what the tree hashes to now.

    Same-version comparison only. A pin written in a frozen version is verifiable — that
    is the whole reason the versions are frozen — but it is reported as legacy so the
    report can say how much of the corpus still speaks the old dialect.
    """
    expected = pin_record(pin.get("digest"), pin.get("digestVersion"))
    if actual.get("digestVersion") != expected["digestVersion"]:
        return False, (
            f"pin is {expected['digestVersion']}, recomputed as "
            f"{actual.get('digestVersion')}: comparing two algorithms proves nothing"
        )
    if actual.get("digest") != expected["digest"]:
        return False, (
            f"{expected['digestVersion']} digest is {actual.get('digest')}, "
            f"pinned {expected['digest']}"
        )
    return True, "matches"
