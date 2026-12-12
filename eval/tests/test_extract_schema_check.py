"""`extract_schema.py --check` has a verdict, and the tree hears it.

Why this file exists
--------------------
Five pinned shapes (run-summary keys, store tables, terminal payload, compaction payload,
event categories, contract keys) are extracted from the Rust sources and the lifecycle
contract, and every FX verifier reads names out of them. `--check` re-extracts and compares,
which is the only thing that notices a rename in `main.rs` before a verifier silently starts
finding `null` where it expected a key.

Nothing ran it. `run_fx.py` shells out to it as a *sibling check* during a real FX4 run, so
the exit code only existed inside a run that needs the product build -- until the 2026-11-29
pass ran it by hand and found it had been red for a while: three pins were behind the source
(`tokensReserved`/`usageReservedRequests`/`verificationStatus` in the run summary,
`context_projection`/`question_answered`/`question_pending` in the categories, and
`delivered_unverified` in the contract's terminal states). A drift notice nobody reads is the
same as no notice, so the verdict is pinned here, in-process, where a push runs it.

What is pinned
--------------
* the shipped pins match the sources today, exit `0`;
* a pin that disagrees with the source exits `1` and names the file -- a check that cannot fail
  is not a check, and the planted drift proves this one still can.
"""
from __future__ import annotations

import importlib.util
import sys

from eval import pool

REPO = pool.REPO_ROOT
MODULE = REPO / "eval/lanes/fx4/extract_schema.py"


def _module():
    """`extract_schema` by path: `eval/lanes/fx4` ships no package (its siblings import by name).

    The directory goes on `sys.path` only while loading -- it is shared with every other test
    in the run, and `fx4/` ships a `make_specs.py` and a `make_bundles.py` that other lanes
    also ship. The module re-adds nothing at call time: it resolves its sources from its own
    `HERE`, and `eval.core` from the repo root it puts on the path itself.
    """
    directory = str(MODULE.parent)
    sys.path.insert(0, directory)
    try:
        spec = importlib.util.spec_from_file_location("extract_schema_under_test", str(MODULE))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if sys.path and sys.path[0] == directory:
            sys.path.pop(0)


def test_the_shipped_pins_are_what_the_sources_say_today(monkeypatch, capsys):
    module = _module()
    monkeypatch.setattr(sys, "argv", ["extract_schema.py", "--check"])
    assert module.main() == 0, (
        "`extract_schema.py --check` reports drift: re-extract with "
        "`python eval/lanes/fx4/extract_schema.py` after deciding the source change is real")
    printed = capsys.readouterr().out
    assert f"{len(module.SOURCES)} file(s)" in printed, printed


def test_a_pin_that_disagrees_with_the_source_exits_non_zero(monkeypatch, tmp_path, capsys):
    module = _module()
    for name in module.SOURCES:
        (tmp_path / name).write_text("{}", encoding="utf-8")
    drifted = sorted(module.SOURCES)[0]
    monkeypatch.setattr(module, "SCHEMA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["extract_schema.py", "--check"])

    assert module.main() == 1
    printed = capsys.readouterr().out
    assert drifted in printed and "drift" in printed, printed


def test_an_absent_pin_is_reported_rather_than_created(monkeypatch, tmp_path, capsys):
    """`--check` must never write: a missing pin is a failure, not a silent re-pin."""
    module = _module()
    missing = sorted(module.SOURCES)[0]
    monkeypatch.setattr(module, "SCHEMA", tmp_path)
    monkeypatch.setattr(sys, "argv", ["extract_schema.py", "--check"])

    assert module.main() == 1
    printed = capsys.readouterr().out
    assert f"absent pin: {missing}" in printed, printed
    assert not any(tmp_path.iterdir()), "--check created a pin file"
