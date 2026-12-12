"""Frozen digest versions, and the one place that admits they are frozen.

`core` owns the algorithm; this module owns the *history* of it. Two things live here
and nothing else may be added:

    SUPPORTED   the versions this build can still verify
    describe()  what each version changes, so a mismatch is diagnosable

A legacy version is not an option a new spec may choose. `eval validate` accepts a legacy
pin because it was written before the canonical version existed, and it reports the count
so the residue is visible; `eval pin` refuses to write one.
"""
from __future__ import annotations

from . import core

#: Versions that may still be verified. Everything except them is a hard error.
SUPPORTED = core.DIGEST_VERSIONS

#: What each frozen version got wrong, in the words of the measurement that found it.
HISTORY = {
    "eval-tree-1": (
        "canonical: relative POSIX paths sorted as UTF-8 bytes, rows `path\\0sha256:<hex>`, "
        "build output excluded"
    ),
    "h0b-tree-0": (
        "H0-B: rows are the canonical rows, but the paths were sorted as `Path` objects, "
        "which on Windows compares norm-case. 35 of 51 fixture trees hash differently "
        "from the canonical version because of that alone (content identical, order not)"
    ),
    "fx3-tree-0": (
        "H0-C FX3: canonical ordering, but rows are `path\\0<hex>` with the `sha256:` "
        "prefix dropped, so every digest differs from every other lane's for the same tree"
    ),
}


def describe(version: str) -> str:
    if version not in SUPPORTED:
        raise core.UnknownDigestVersion(
            f"{version!r} is not a known digest version; have {list(SUPPORTED)}"
        )
    return f"{version}: {HISTORY[version]}"


def migration_note(version: str) -> str:
    """What a spec pinned in `version` has to know when it moves to the canonical one."""
    if version == core.DIGEST_VERSION:
        return "already canonical"
    if version == "h0b-tree-0":
        return (
            "content-preserving: the row multisets are identical, so the converted "
            "digest can be re-derived by re-sorting the same rows"
        )
    if version == "fx3-tree-0":
        return (
            "content-preserving: only the row spelling changes, so the converted digest "
            "can be re-derived by re-prefixing the same rows"
        )
    raise core.UnknownDigestVersion(version)
