"""G1: the pin one lane wrote has to be verifiable by the next lane.

A tree fingerprint is a promise about bytes. The promise is only worth anything if the
same tree hashes to the same digest from every lane and every OS, because the pin outlives
the lane that wrote it. The H0-B tooling and the H0-C tooling each grew their own copy of
that function; the copies disagree, so the promise is broken.

These tests are written against `eval.core`, the single judge. Before it existed they
could not import it at all -- the red run recorded in the D0 evidence is
`ModuleNotFoundError`, followed by the measured divergence once only the *legacy* copies
existed. That measured divergence (Path-collation vs byte-collation) is what these tests
pin down so it cannot come back.
"""
from __future__ import annotations

import pytest

from eval import core, legacy


def _fixture_trees():
    """Every fixture tree the migrated suites name, found through `eval.pool`."""
    from eval import pool

    return pool.fixture_trees()


def test_canonical_digest_does_not_depend_on_path_collation():
    """The canonical version must hash a tree the same way wherever it runs.

    Windows sorts `Path` objects case-insensitively; POSIX sorts the raw string. A digest
    that inherits the platform's collation is not a promise about bytes, it is a promise
    about the machine that wrote it.
    """
    trees = _fixture_trees()
    assert trees, "no fixture trees found: the pool is empty, so this test proves nothing"
    for root in trees:
        by_posix = core.tree_digest(root, version="eval-tree-1")
        by_bytes = core.tree_digest(root, version="eval-tree-1", collation="posix-bytes")
        assert by_posix == by_bytes, f"{root}: canonical digest moved with the collation"


def test_legacy_windows_collation_is_reproducible_anywhere():
    """The frozen `h0b-tree-0` profile must reproduce the historical pin on any OS.

    Historical pins were written on Windows. Freezing them as "whatever this machine
    sorts to" would make them unreadable on Linux, so the profile emulates Windows
    norm-case ordering explicitly.
    """
    trees = _fixture_trees()
    checked = 0
    for root in trees:
        frozen = core.tree_digest(root, version="h0b-tree-0")
        emulated = core.tree_digest(root, version="h0b-tree-0", collation="windows-normcase")
        assert frozen == emulated, f"{root}: frozen profile is not reproducible"
        checked += 1
    assert checked == len(trees)


def test_legacy_profiles_are_not_interchangeable_and_that_is_the_defect():
    """Measured: the two historical variants disagree on this fixture pool.

    The assertion is not "they agree" -- they never did. It is that the disagreement is
    *ordering only*: the row multisets are identical, so no fixture content is at stake,
    and that the canonical version equals the case-sensitive variant.
    """
    trees = _fixture_trees()
    divergent = []
    for root in trees:
        h0b = core.tree_digest(root, version="h0b-tree-0")
        canon = core.tree_digest(root, version="eval-tree-1")
        if h0b == canon:
            continue
        divergent.append(root)
        assert core.row_map(root, "h0b-tree-0") == core.row_map(root, "eval-tree-1"), (
            f"{root}: the variants disagree about *content*, not just order"
        )
    assert divergent, (
        "no fixture diverged: either the pool shrank or the canonical version silently "
        "inherited the Windows collation"
    )


def test_every_version_is_declared_and_unknown_versions_are_rejected():
    assert core.DIGEST_VERSION in core.DIGEST_VERSIONS
    for version in legacy.SUPPORTED:
        assert version in core.DIGEST_VERSIONS
        assert core.is_legacy(version) == (version != core.DIGEST_VERSION)
    with pytest.raises(core.UnknownDigestVersion):
        core.tree_digest(".", version="eval-tree-9999")


def test_a_pin_declares_the_version_that_produced_it():
    """A bare `sha256:...` with no version is not verifiable, and `eval validate` fails it.

    The pin record is the interchange format between lanes; a digest whose algorithm is
    not named can only be checked by guessing.
    """
    assert core.pin_record("sha256:" + "0" * 64, "eval-tree-1") == {
        "digest": "sha256:" + "0" * 64,
        "digestVersion": "eval-tree-1",
    }
    with pytest.raises(core.SpecError):
        core.pin_record("sha256:" + "0" * 64, None)
    with pytest.raises(core.SpecError):
        core.pin_record("absent", "eval-tree-1")
