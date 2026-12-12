"""`--check` is one predicate now, and these are the two things that could take it back.

Why this file exists
--------------------
`eval/spec_check.py` holds the only implementation of *"is the spec on disk the one I would
write?"*. Five lane generators used to answer it five ways, and two of those ways were
blind: `fx1` compared parsed payloads, so line endings, indentation and key order could
move without a word; `fx2` compared `read_text()` against `json.dumps(...)`, and `read_text`
translates CRLF back to LF, so a spec whose newlines moved read back identical. Measured
before the fix: 245 CRLFs stripped from one spec, bytes plainly different, `--check` still
said `changed=0`.

Two separate promises, so two groups of tests:

* **The predicate** -- one rewritten line ending has to be a drift, a field has to be
  named with its old and new value, and a `pinHistory` has to be reported as one value
  rather than walked entry by entry.
* **The wiring** -- all five generators have to be calling it. That is the entire result of
  the refactor, and a sixth lane that hand-rolls `json.loads(...) != spec` puts the tree
  back where it started with nothing in the suite to notice.

What is deliberately not here: *which* fields a lane inherits (`pinHistory`, the binary
pin). That is per lane, `eval/tests/test_spec_generator_check.py` covers the two lanes that
own such fields, and this file must not become a second opinion about it.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from eval import pool, spec_check

LANES = {
    "real": pool.LANES / "real" / "make_specs.py",
    "fx1": pool.LANES / "fx1" / "make_specs.py",
    "fx2": pool.LANES / "fx2" / "make_specs.py",
    "fx3": pool.LANES / "fx3" / "fixturegen" / "make_specs.py",
    "h0b": pool.LANES / "h0b" / "make_specs.py",
}

#: A document small enough to reason about, nested so the field walk has something to walk.
DOCUMENT = {"ids": {"scenario": "X", "sample": "x-1"},
            "budgets": {"maxRequests": 0},
            "criteria": [{"id": "a", "expect": "pass"}]}


def _write(path: Path, payload: dict, *, newline: str) -> Path:
    """`payload` at `path`, with the newlines a writer of that mode would land."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))
    return path


# ------------------------------------------------------------------- the predicate
def test_a_newline_only_change_is_a_drift(tmp_path, capsys):
    """The exact blindness `fx1` and `fx2` shipped: same JSON, different bytes on disk.

    Without this, a spec edited outside the generator by an editor that normalises line
    endings reads as current for ever, and the gate's silence is indistinguishable from
    agreement.
    """
    on_disk = _write(tmp_path / "specs" / "a.json", DOCUMENT, newline="\r\n")
    expected = (json.dumps(DOCUMENT, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    assert on_disk.read_bytes() != expected, "the two must differ only in line endings"

    code = spec_check.report(tmp_path, [(on_disk, DOCUMENT, expected)])

    report = capsys.readouterr().out
    assert code == 1, report
    assert "DRIFT specs/a.json" in report, report
    assert "line endings or formatting only" in report, report


def test_a_current_file_is_silent(tmp_path, capsys):
    """The other half: a report that fires on a current tree is trained out of use."""
    on_disk = _write(tmp_path / "specs" / "a.json", DOCUMENT, newline="\r\n")
    expected = on_disk.read_bytes()

    assert spec_check.report(tmp_path, [(on_disk, DOCUMENT, expected)]) == 0
    assert "specs match the builder: 1 file(s)" in capsys.readouterr().out


def test_a_missing_spec_is_a_creation_not_a_difference(tmp_path, capsys):
    """A generator that stopped emitting a spec has to say so; "no file" is not "no drift"."""
    absent = tmp_path / "specs" / "gone.json"
    expected = (json.dumps(DOCUMENT, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    assert spec_check.report(tmp_path, [(absent, DOCUMENT, expected)]) == 1
    report = capsys.readouterr().out
    assert "MISSING specs/gone.json" in report, report
    assert "a write would create it" in report, report


def test_a_moved_field_is_named_with_both_values(tmp_path, capsys):
    """A reader has to get "file + field + old -> new" without opening sixty lines of JSON."""
    on_disk = _write(tmp_path / "specs" / "a.json",
                     {"ids": {"scenario": "X", "sample": "OLD"},
                      "budgets": {"maxRequests": 7},
                      "criteria": [{"id": "a", "expect": "pass"}]}, newline="\r\n")

    spec_check.report(tmp_path, [(on_disk, DOCUMENT, on_disk.read_bytes()[:-1])])

    report = capsys.readouterr().out
    assert "ids/sample: OLD -> x-1" in report, report
    assert "budgets/maxRequests: 7 -> 0" in report, report


def test_differences_reach_into_lists_by_index():
    """`criteria` is a list of dicts; a report that stopped at the list is a report about
    nothing."""
    before = {"criteria": [{"id": "a", "expect": "fail"}]}
    after = {"criteria": [{"id": "a", "expect": "pass"}]}

    assert spec_check.differences(before, after) == [("criteria[0]/expect", "fail", "pass")]


def test_the_pin_ledger_is_compared_whole():
    """One moved entry is the story; eleven lines about `movedAt` is not.

    `pinHistory` belongs to `eval/tools/repin.py`, so a reader needs to hear "the ledger
    changed" -- walking its interior turns one drift into a wall of timestamps.
    """
    before = {"pinHistory": [{"what": "x", "old": "a", "new": "b", "at": "2026-01-01"}]}
    after = {"pinHistory": [{"what": "x", "old": "a", "new": "b", "at": "2026-02-02"}]}

    assert spec_check.differences(before, after) == [("pinHistory", before["pinHistory"],
                                                      after["pinHistory"])]


@pytest.mark.parametrize("before, after, expected", [
    ([{"what": "x"}], spec_check.ABSENT, "the pin ledger would be dropped (1 entries)"),
    (spec_check.ABSENT, [{"what": "x"}], "the pin ledger would be invented (1 entries)"),
    ([], [{"what": "x"}], "the pin ledger would change (0 entries -> 1 entries)"),
])
def test_the_ledger_note_says_which_way_it_moved(before, after, expected):
    """`dropped`, `invented` and `changed` are three different accidents."""
    assert spec_check.ledger_note(spec_check.PIN_LEDGER, before, after).startswith(expected)
    assert spec_check.ledger_note("fixture/fingerprint", before, after) == ""


# ---------------------------------------------------------------------- the wiring
def _load(name: str, path: Path):
    """A lane generator, loaded by path: these lanes ship no package."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("lane", sorted(LANES))
def test_every_generator_checks_through_the_shared_gate(lane):
    """The five `--check`s are one predicate, and this is the assertion that keeps it so.

    A lane that grew its own comparison again would pass every other test in this suite --
    its own specs would still match -- and only this line would be red.
    """
    module = _load(f"spec_check_wiring_{lane}", LANES[lane])

    assert getattr(module, "spec_check", None) is spec_check, (
        f"{lane} does not compare through eval/spec_check.py: "
        f"{getattr(module, 'spec_check', None)!r}")
