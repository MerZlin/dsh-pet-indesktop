"""No `eval/` module may spell the evidence archive or the product tree as a literal.

Why this file exists
--------------------
This defect is on its third appearance. The evidence path was written out by hand in module
after module -- one machine's absolute checkout path -- so the fingerprints, fixture paths
and probe commands produced from it described that machine instead of the tree the pin
named. `spec_factory.py` and `extract_schema.py` were fixed first; then `repin.py`,
`migrate_assets.py`, `test_rejudge_verdict.py` and a mis-named `EVIDENCE_45` in
`h0b_core.py` turned out to be the same defect wearing different names.
`test_harness_binary_entry.py` pins this rule for the *binary* slot only, so nothing watched
these two trees, and the defect grew back twice without one test going red.

The rule the two trees follow
-----------------------------
* The archive sits *beside* the checkout -- `<family>/worktrees/<wt>` maps to
  `<family>/evidence/45` -- so it is derived once, in `eval/pool.py` (`ARCHIVE_ROOT`), and the
  lanes read that instead of spelling it. The anchor has to clear `worktrees/`:
  `<checkout>/evidence/45` is a different tree on disk, and pointing at it silently grades the
  wrong directory. `spec_factory.E45` forwards to the same constant, so the pin builder and the
  lanes cannot disagree about which bytes a fingerprint describes.
* The product tree is not inside this repo at all, so there is nothing to derive it from.
  `DSH_PET_REPO` names it, and every reader spells the same fallback.

What is pinned
--------------
* no unregistered literal anywhere under `eval/`, and no *second* literal added to a file
  that is already listed;
* every registered exception still carries the literal it excuses, so the list cannot rot
  into a rubber stamp after the code it described is gone;
* the archive root has one derivation, and the migration's own rewrite prefixes agree with
  it.

Detection reads the *code*, not the prose: each module is parsed and its string constants
are inspected, so a comment may discuss the archive without counting as an offence -- but a
**docstring** is a string constant and does count, which is why `eval/pool.py` writes
`<family>` where it means one machine's directory name. A
module that fails to parse fails this file rather than being skipped -- a sweep that skips
what it cannot read is how a literal hides. Third-party tool paths
(`C:/Program Files/...`) are a different family with a different argument, and are outside
this file's subject.
"""
from __future__ import annotations

import ast
import importlib

import pytest

from eval import harness_identity, pool
from eval.tools import migrate_assets as migration
from eval.tools import repin

EVAL = pool.EVAL_ROOT
REPO = pool.REPO_ROOT

#: The two trees, by the token both of their spellings carry. `dsh-pet-4.5` is the family
#: root this checkout and the archive live under; `dsh-pet-wt-main` is the product checkout.
#: A literal containing either is a machine path, whether it was written with `/` or `\`.
SIGNATURES = ("dsh-pet-4.5", "dsh-pet-wt-main")

#: Literals that must be literals. Each one is the *bottom* of its own resolution chain, so
#: there is nothing below it to derive from, and the note says what the literal is for.
BY_DESIGN = {
    # The binary resolver's default slot: `PET_HARNESS_BIN` overrides it, `repin` compares a
    # declared path against it, and `test_harness_binary_entry.py` requires this spelling to
    # live in this module and nowhere else. Deriving it from this file's own location would
    # move the canonical slot whenever `eval/` is copied -- which it was, out of the archive.
    # So the value is read from the resolver rather than copied: that test fails if a second
    # file spells the canonical path, and the fact it guards is already pinned there. What
    # this registry adds is that the literal is *known* to be here, not that it was retyped.
    "eval/harness_identity.py": (harness_identity.DEFAULT_BINARY.as_posix(),),
    # The product tree is a separate checkout, so a derived root here would name this
    # harness worktree and the probes would fail slowly inside the child instead of loudly at
    # resolution. The fallback stays: without it a machine that has not exported the entry
    # points the probe at the harness repo and calls the resulting ImportError a product
    # failure.
    "eval/lanes/h0b/run_gates.py": ("D:/dsh-pet-wt-main",),
    # The same `DSH_PET_REPO` convention, read by the probes themselves. These two spell the
    # fallback for the same reason as `run_gates.py`, and are the pattern it copies.
    "eval/lanes/h0b/probes/ipc_probe.py": ("D:/dsh-pet-wt-main",),
    "eval/lanes/h0b/probes/product_capability.py": ("D:/dsh-pet-wt-main",),
    # The migration's origin, and the four prefixes it searched for inside the bytes it
    # copied. The tool ran once, on the machine that held the archive: these are a record of
    # one archive's own spelling, matched byte for byte, not a path this checkout derives.
    # Every other reader derives the archive, and `repin` takes it from here so the two
    # cannot drift apart (see the third test below).
    "eval/tools/migrate_assets.py": (
        "D:/dsh-pet-4.5/evidence/45",
        "D:/dsh-pet-4.5/evidence/45/h0c/",
        "D:\\dsh-pet-4.5\\evidence\\45\\h0c\\",
        "D:/dsh-pet-4.5/evidence/45/h0b/",
        "D:\\dsh-pet-4.5\\evidence\\45\\h0b\\",
    ),
}

#: The same defect, in files a batch was not allowed to touch -- **empty as of the 2026-11-29
#: eval pass**, which is the point: each of the eleven copies this registry used to excuse was
#: replaced by a derivation (`eval.pool.ARCHIVE_ROOT` / `FAMILY_ROOT` / `REPO_ROOT`, or
#: `spec_factory.E45` where the pin builder already answered). The mapping stays rather than
#: being deleted so the *next* copy has somewhere to be caught instead of somewhere to hide: a
#: literal in an unlisted file still turns the first test red, and so does a second literal in
#: a file somebody re-lists here. An entry added back must say where the derivation is.
STALE_COPIES: dict = {}

#: `(relative path, literal, why)` for the two groups, so the report of a rotting entry names
#: the entry rather than a line number.
EXCUSED = {**BY_DESIGN, **STALE_COPIES}


def _rows():
    for relative, values in sorted(EXCUSED.items()):
        why = "by-design" if relative in BY_DESIGN else "stale copy"
        for index, value in enumerate(values):
            yield pytest.param(relative, value, why, id=f"{relative}-{index}")


_ROWS = list(_rows())


def _modules() -> list:
    """Every Python module under `eval/` except this test package, which is the exemption."""
    return [path for path in sorted(EVAL.rglob("*.py"))
            if "__pycache__" not in path.parts
            and path.relative_to(EVAL).as_posix().split("/")[0] != "tests"]


def _literals(relative: str) -> list:
    """`(line, value)` for every string constant in a module, docstrings included.

    Parsed rather than grepped: a comment explaining the archive is not an offence, and a
    module that will not parse raises here instead of being quietly skipped.
    """
    path = REPO / relative
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _sweep() -> dict:
    """`{relative path: (literals...)}` for every module that still spells one of the trees."""
    found = {}
    for path in _modules():
        relative = path.relative_to(REPO).as_posix()
        hits = tuple(sorted({value for _line, value in _literals(relative)
                             if any(signature in value for signature in SIGNATURES)}))
        if hits:
            found[relative] = hits
    return found


def test_the_sweep_reads_the_whole_eval_tree():
    """A walk that stopped early would make the next test green for the wrong reason."""
    modules = [path.relative_to(REPO).as_posix() for path in _modules()]
    assert len(modules) > 500, f"the sweep only found {len(modules)} modules under {EVAL}"
    for known in ("eval/lanes/h0b/h0b_core.py", "eval/lanes/fx2/t04/make_artifacts.py",
                  "eval/tools/repin.py", "eval/verify.py"):
        assert known in modules, f"the sweep missed {known}"
    assert not any(relative.startswith("eval/tests/") for relative in modules)


def test_no_eval_module_spells_the_archive_or_the_product_tree_as_a_literal():
    found = _sweep()
    grew = sorted(set(found) - set(EXCUSED))
    extra = sorted(f"{relative}: {value!r}"
                   for relative in set(found) & set(EXCUSED)
                   for value in set(found[relative]) - set(EXCUSED[relative]))
    assert not grew and not extra, (
        "the evidence archive and the product tree are derived, never spelled: the archive "
        "is `REPO_ROOT.parents[1] / \"evidence\" / \"45\"`, the product is named by "
        "DSH_PET_REPO. A literal here describes one machine's checkout, so every pin, "
        "fingerprint and probe command built from it describes that machine instead of the "
        f"tree it names. Unregistered modules: {grew}; unregistered literals in a listed "
        f"module: {extra}"
    )


@pytest.mark.parametrize("relative,value,why", _ROWS)
def test_each_registered_exception_is_still_what_it_excuses(relative, value, why):
    """The registry must collapse when the code it describes is cleaned up, not outlive it."""
    assert (REPO / relative).is_file(), (
        f"{relative} is registered as a {why} literal but the module is gone; drop the entry")
    assert value in {literal for _line, literal in _literals(relative)}, (
        f"{relative} no longer carries {value!r} -- the {why} this list excuses has been "
        "cleaned up, so its entry has to go with it")


def test_the_archive_root_is_derived_once_and_the_migration_prefixes_agree():
    """One archive root, and the prefixes the proofs strip agree with it.

    `repin.unmigrate` rewrites `migration.REWRITES` prefixes back to the archive before it
    compares bytes. Two roots that disagreed by one character would turn every
    `path-prefix-only` proof into "differs from its original in more than path prefixes" --
    on one machine only, which is the failure mode this whole file is about.
    """
    spec_factory = importlib.import_module("eval.lanes.h0b.spec_factory")
    assert repin.EVIDENCE_ROOT == migration.EVIDENCE == spec_factory.E45, (
        "the builders, the migration and the proofs must name one archive: "
        f"{spec_factory.E45} / {migration.EVIDENCE} / {repin.EVIDENCE_ROOT}")
    assert REPO not in spec_factory.E45.parents, (
        f"{spec_factory.E45} sits inside {REPO}; the archive is beside the checkout, one "
        "level above `worktrees/`, and `REPO_ROOT/evidence/45` is a different tree")
    root = str(migration.EVIDENCE).replace("\\", "/")
    strays = [prefix for prefix, _replacement in migration.REWRITES
              if not prefix.replace("\\", "/").startswith(root + "/")]
    assert not strays, f"rewrite prefixes outside the archive root {root}: {strays}"
