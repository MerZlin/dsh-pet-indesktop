"""`eval/PIN-HISTORY.json` states moves, and `unpin` reverts the sites they landed in.

The failure these tests exist to prevent is a ledger shaped like a *join* rather than like
a fact: one rebuilt binary landing in 108 pins was written as 108 rows, each repeating the
same `old`, the same `new` and the same `source`. Two consequences, both measured on this
corpus on 2026-11-29:

* a reader could not tell 108 moved assets from one move with 108 sites (the A9
  acceptance: rows == moved assets);
* `unpin` re-walked every spec once per row and reported **230** sites to change over the
  corpus that physically holds **108**, then could not say whether its own count or the
  ledger's was the wrong one.

So the checks come in three groups: the contract (`fold`, `problems`), the writer
(`repin.apply_pin` states the field it moved), and the reader (`unpin` reverts by value,
counts the physical sites, cross-checks the ledger's claim, is idempotent, and marks the
move once). The rollback half runs on a throwaway copy of a two-spec tree -- never on this
one, because reverting is the whole point and a test must not un-verify the release.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval import core, pool
from eval.tools import pin_ledger as ledger_module
from eval.tools import repin, unpin

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
NEWER = "sha256:" + "c" * 64


def _legacy_row(spec: str, what: str, *, old=OLD, new=NEW, at=None, version="h0b-tree-0",
                source=None):
    """One row in the pre-contract shape: a move, one pin site per row."""
    row = {"suiteId": "gate-h0b", "spec": spec, "cell": "scenario/sample@attempt-1",
           "what": what,
           "source": source or str(pool.REPO_ROOT / "target/debug/pet-harness.exe"),
           "old": old, "new": new, "digestVersion": version, "kind": "binary-rebuild",
           "detail": "a build output; there is no archive copy"}
    if at is not None:
        row["at"] = at
    return row


# --------------------------------------------------------------------- the contract
def test_one_asset_move_folds_into_one_row_with_its_coverage():
    rows = [_legacy_row(f"lanes/l/specs/S/S-{index}.json", "binary") for index in range(3)]
    rows.append(_legacy_row("lanes/l/specs/S/S-0.json", "fixture"))

    moves = ledger_module.fold(rows, root=Path("."), updated_at="2026-11-29T07:16:14")

    assert len(moves) == 1, "four rows of one digest change were not read as one move"
    move = moves[0]
    assert (move["old"], move["new"], move["kind"]) == (OLD, NEW, "binary-rebuild")
    assert move["at"] == "2026-11-29T07:16:14", (
        "a pre-contract row has no timestamp of its own; the ledger's write stamp is the "
        "only one it ever had")
    assert move["specCount"] == 3 and move["siteCount"] == 4, (
        f"coverage should be 3 specs / 4 sites, got {move['specCount']}/{move['siteCount']}")
    assert ledger_module.problems(move) == [], ledger_module.problems(move)
    roles = sorted(site["what"] for site in ledger_module.sites_of(move))
    assert roles == ["binary", "binary", "binary", "fixture"], (
        "the pin roles the old rows recorded must survive the fold")


def test_the_moved_fields_are_proved_from_the_spec_not_guessed(tmp_path):
    """A folded row states the JSON path only when the spec really holds the digest there."""
    spec = tmp_path / "s.json"
    core.write_json(spec, {"fixture": {"source": "x", "fingerprint": NEW},
                           "surface": {"binary": "y", "binaryFingerprint": NEW}})
    move = ledger_module.fold([_legacy_row("s.json", "fixture"),
                               _legacy_row("s.json", "binary")],
                              root=tmp_path, updated_at="t")[0]
    proved = {site["what"]: site["path"] for site in ledger_module.sites_of(move)}
    assert proved == {"fixture": "fixture.fingerprint",
                      "binary": "surface.binaryFingerprint"}, proved


def test_a_path_that_cannot_be_proved_is_stated_as_null(tmp_path):
    """The spec has moved on: the role is the truth the old row carries, the path is not."""
    spec = tmp_path / "s.json"
    core.write_json(spec, {"fixture": {"source": "x", "fingerprint": NEWER}})
    move = ledger_module.fold([_legacy_row("s.json", "fixture")], root=tmp_path, updated_at="t")[0]
    assert ledger_module.sites_of(move) == [{"what": "fixture", "path": None}]


def test_a_summarized_row_and_a_pre_contract_row_of_one_move_merge():
    """Re-running a re-pin must neither double-count nor drop the older row."""
    summarized = ledger_module.summarize(
        at="2026-11-29T00:00:00", kind="binary-rebuild", source="s", old=OLD, new=NEW,
        detail="d", coverage_rows=[ledger_module.coverage_row(
            "a.json", "cell-a", "h0b-tree-0", [ledger_module.site("binary", "surface"
                                                                  ".binaryFingerprint")])])
    legacy = _legacy_row("b.json", "fixture", source="s")
    moved = ledger_module.fold([summarized, legacy], root=Path("."), updated_at="t")
    assert len(moved) == 1
    assert (moved[0]["specCount"], moved[0]["siteCount"]) == (2, 2)


def test_a_row_whose_counts_contradict_its_coverage_is_reported():
    entry = ledger_module.summarize(
        at="t", kind="binary-rebuild", source="s", old=OLD, new=NEW, detail="d",
        coverage_rows=[ledger_module.coverage_row(
            "a.json", "c", "v", [ledger_module.site("binary", "surface.binaryFingerprint")])])
    assert ledger_module.problems(entry) == []

    lied = {**entry, "siteCount": 108}
    assert any("siteCount" in problem for problem in ledger_module.problems(lied)), (
        "the ledger's headline count must not be able to disagree with the rows it sums")
    short = {**entry, "specCount": 60}
    assert any("specCount" in problem for problem in ledger_module.problems(short))


def test_the_ledger_holds_one_row_per_moved_asset():
    """A9's acceptance, as a machine check on the file `repin --write` writes.

    Red on the corpus of 2026-11-29 (`108` rows / `1` digest change); the fold is what
    makes it green without deleting the record.
    """
    rows = (core.read_json(ledger_module.LEDGER).get("entries") or [])
    if not rows:
        pytest.skip("the ledger holds no moves yet")
    assert all(isinstance(row.get("specs"), list) for row in rows), (
        "a row is in the pre-contract shape (one row per pin site); run "
        "`python eval/tools/repin.py --write --allow-binary`")
    distinct = {(row["source"], row["old"], row["new"], row["kind"]) for row in rows}
    assert len(rows) == len(distinct), (
        f"{len(rows)} ledger rows describe {len(distinct)} moved assets; a row must be a "
        "move, not a pin site")
    for row in rows:
        assert ledger_module.problems(row) == [], ledger_module.problems(row)


def test_the_corpus_ledger_covers_the_sites_that_really_moved():
    """`siteCount` is a claim about the corpus, so it is checked against the corpus."""
    rows = (core.read_json(ledger_module.LEDGER).get("entries") or [])
    if not rows:
        pytest.skip("the ledger holds no moves yet")
    for row in rows:
        for spec_row in row["specs"]:
            spec = pool.EVAL_ROOT / spec_row["spec"]
            if not spec.is_file():
                continue
            holding = set(ledger_module.find_values(core.read_json(spec), row["new"]))
            proved = {site["path"] for site in spec_row["sites"] if site["path"]}
            if not holding:
                continue  # a later move superseded this one in that spec
            assert proved <= holding, (
                f"{spec_row['spec']}: the ledger claims {sorted(proved - holding)} holds "
                f"{row['new']}, the spec does not")


# ------------------------------------------------------------------------ the writer
def test_apply_pin_states_the_field_it_moved():
    raw = {"fixture": {"source": "x", "fingerprint": OLD},
           "oracle": {"fingerprints": {"hidden": OLD}},
           "surface": {"binary": "y", "binaryFingerprint": OLD}}
    history = {"kind": "binary-rebuild", "detail": "d"}
    row = {"what": "oracle", "pinned": OLD, "actual": NEW, "digestVersion": "h0b-tree-0"}
    assert repin.apply_pin(raw, row, history, "t") == [
        {"what": "oracle", "path": "oracle.fingerprints.hidden"}], (
        "the writer must say where it wrote; a role label is not a location")

    row = {"what": "binary", "pinned": OLD, "actual": NEW, "digestVersion": "h0b-tree-0"}
    assert repin.apply_pin(raw, row, history, "t") == [
        {"what": "binary", "path": "surface.binaryFingerprint"}]
    assert raw["surface"]["binaryFingerprint"] == NEW


def test_apply_pin_returns_nothing_when_the_pin_is_not_the_stale_one():
    raw = {"fixture": {"source": "x", "fingerprint": NEWER}}
    row = {"what": "fixture", "pinned": OLD, "actual": NEW, "digestVersion": "h0b-tree-0"}
    assert repin.apply_pin(raw, row, {"kind": "binary-rebuild", "detail": "d"}, "t") == []
    assert "pinHistory" not in raw, "a refused row must leave no move record behind"


# ------------------------------------------------------------------------ the reader
SPEC = {
    "specVersion": "h0c-scenario-1",
    "scenario": "scenario-a",
    "sample": "sample-1",
    "allowedPaths": [],
    "boundaries": {},
    "budgets": {},
    "terminalExpectations": {"exitCodes": [0]},
    "criteria": [{"id": "exit", "kind": "exit-code", "expect": 0}],
}


def _covered_spec(name: str, *, fixture=NEW, surface=NEW) -> dict:
    return {
        **SPEC,
        "scenario": name,
        "fixture": {"source": "fixture-a", "kind": "file", "fingerprint": fixture},
        "oracle": {},
        "surface": {"kind": "ipc", "binary": "pet-harness.exe", "binaryFingerprint": surface},
        "pinHistory": [{"what": "binary", "old": OLD, "new": NEW, "at": "t"}],
    }


@pytest.fixture()
def rollback_tree(tmp_path, monkeypatch):
    """A throwaway spec tree plus a ledger naming one move that landed in it.

    `unpin.ROOT`/`unpin.HISTORY` are the two seams; the real tree is never opened for
    writing by anything in this file.
    """
    specs = tmp_path / "lane" / "specs"
    specs.mkdir(parents=True)
    core.write_json(specs / "a.json", _covered_spec("scenario-a"))
    core.write_json(specs / "b.json", _covered_spec("scenario-b", surface=None))
    (specs / "b.json").write_text(
        json.dumps({**_covered_spec("scenario-b"), "surface": {"kind": "ipc", "binary": "p"}},
                   indent=2) + "\n", encoding="utf-8")
    covered = [ledger_module.coverage_row(
        "lane/specs/a.json", "scenario-a/sample-1@attempt-1", "h0b-tree-0",
        [ledger_module.site("fixture", "fixture.fingerprint"),
         ledger_module.site("binary", "surface.binaryFingerprint")]),
        ledger_module.coverage_row(
        "lane/specs/b.json", "scenario-b/sample-1@attempt-1", "h0b-tree-0",
        [ledger_module.site("fixture", "fixture.fingerprint")])]
    move = ledger_module.summarize(at="2026-11-29T07:16:14", kind="binary-rebuild",
                                   source=str(tmp_path / "pet-harness.exe"), old=OLD, new=NEW,
                                   detail="a build output; there is no archive copy",
                                   coverage_rows=covered)
    ledger = {"entries": [move], "updatedAt": "2026-11-29T07:16:14", "refused": []}
    ledger_path = tmp_path / "PIN-HISTORY.json"
    core.write_json(ledger_path, ledger)
    monkeypatch.setattr(unpin, "ROOT", tmp_path)
    monkeypatch.setattr(unpin, "HISTORY", ledger_path)
    return tmp_path, ledger_path, specs


def _report(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_unpin_reverts_every_site_counts_them_and_marks_the_move_once(rollback_tree, capsys):
    _root, ledger_path, specs = rollback_tree
    histories = {path.name: (path.read_text(encoding="utf-8"))
                 for path in specs.glob("*.json")}

    assert unpin.main(["--write"]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 3, report
    assert report["pinSitesDeclared"] == 3, report
    assert report["specsToChange"] == 2 and report["movesToRevert"] == 1, report
    assert report["siteDrift"] == [], report
    for path in specs.glob("*.json"):
        raw = core.read_json(path)
        assert raw["fixture"]["fingerprint"] == OLD, path.name
        assert raw.get("surface", {}).get("binaryFingerprint") in (None, OLD), path.name
        assert path.read_text(encoding="utf-8").count(NEW) == 1, (
            f"{path.name}: the only remaining `new` must be the move record")

    ledger = core.read_json(ledger_path)
    assert len(ledger["entries"]) == 1, "the move is one row, and it stays one row"
    marked = [row for row in ledger["entries"] if "revertedAt" in row]
    assert len(marked) == 1, "the revert is marked once, on the move"
    assert marked[0]["revertedBy"] == unpin.TOOL

    # The record of the move survives: it is the evidence that a revert happened at all.
    for path in specs.glob("*.json"):
        assert json.loads(path.read_text(encoding="utf-8"))["pinHistory"][0]["new"] == NEW
        assert json.loads(path.read_text(encoding="utf-8"))["pinHistory"] == json.loads(
            histories[path.name])["pinHistory"], path.name


def test_a_second_write_reverts_nothing_and_writes_nothing(rollback_tree, capsys):
    _root, ledger_path, specs = rollback_tree
    unpin.main(["--write"])
    _report(capsys)
    before = {path.name: path.read_bytes() for path in specs.glob("*.json")}
    ledger_before = ledger_path.read_bytes()

    assert unpin.main(["--write"]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 0, report
    assert report["alreadyReverted"] == 1, report
    assert report["specsWritten"] == 0 and report["ledgerWritten"] is False, report
    assert {path.name: path.read_bytes() for path in specs.glob("*.json")} == before
    assert ledger_path.read_bytes() == ledger_before, (
        "a reverted ledger was rewritten again: the marker's timestamp moved")


def test_the_report_mode_writes_nothing(rollback_tree, capsys):
    _root, ledger_path, specs = rollback_tree
    before = {path.name: path.read_bytes() for path in specs.glob("*.json")}
    ledger_before = ledger_path.read_bytes()

    assert unpin.main([]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 3 and report["written"] is False, report
    assert {path.name: path.read_bytes() for path in specs.glob("*.json")} == before
    assert ledger_path.read_bytes() == ledger_before


def test_unpin_folds_a_pre_contract_ledger_before_reverting_it(tmp_path, monkeypatch, capsys):
    """The ledger on disk when this was written held 108 rows for one move."""
    specs = tmp_path / "lane" / "specs"
    specs.mkdir(parents=True)
    core.write_json(specs / "a.json", _covered_spec("scenario-a"))
    rows = [_legacy_row("lane/specs/a.json", "fixture"),
            _legacy_row("lane/specs/a.json", "binary")]
    first = _legacy_row("lane/specs/a.json", "fixture")
    first.pop("source")
    first["source"] = rows[0]["source"]
    ledger_path = tmp_path / "PIN-HISTORY.json"
    core.write_json(ledger_path, {"entries": rows, "updatedAt": "2026-11-29T07:16:14"})
    monkeypatch.setattr(unpin, "ROOT", tmp_path)
    monkeypatch.setattr(unpin, "HISTORY", ledger_path)

    assert unpin.main(["--write"]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 2, report
    ledger = core.read_json(ledger_path)
    assert len(ledger["entries"]) == 1, (
        "reverting a per-site ledger must leave one row: a marker per row would say the "
        "one move was reverted 108 times")
    assert sum(1 for row in ledger["entries"] if "revertedAt" in row) == 1


def test_a_chain_is_reverted_newest_first(tmp_path, monkeypatch, capsys):
    """`x → y → z` in one spec: reverting in ledger order would stop at `y`."""
    specs = tmp_path / "lane" / "specs"
    specs.mkdir(parents=True)
    core.write_json(specs / "a.json", {
        **_covered_spec("scenario-a", fixture=NEWER),
        "surface": {"kind": "ipc", "binary": "p"}})
    ledger_path = tmp_path / "PIN-HISTORY.json"
    rows = [
        ledger_module.summarize(at="2026-11-28T00:00:00", kind="binary-rebuild", source="s",
                                old=OLD, new=NEW, detail="first",
                                coverage_rows=[ledger_module.coverage_row(
                                    "lane/specs/a.json", "c", "v",
                                    [ledger_module.site("fixture", "fixture.fingerprint")])]),
        ledger_module.summarize(at="2026-11-29T00:00:00", kind="binary-rebuild", source="s",
                                old=NEW, new=NEWER, detail="second",
                                coverage_rows=[ledger_module.coverage_row(
                                    "lane/specs/a.json", "c", "v",
                                    [ledger_module.site("fixture", "fixture.fingerprint")])]),
    ]
    core.write_json(ledger_path, {"entries": rows, "updatedAt": "2026-11-29T00:00:00"})
    monkeypatch.setattr(unpin, "ROOT", tmp_path)
    monkeypatch.setattr(unpin, "HISTORY", ledger_path)

    assert unpin.main(["--write"]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 2, report
    assert report["siteDrift"] == [], report
    assert core.read_json(specs / "a.json")["fixture"]["fingerprint"] == OLD, (
        "the chain reverted to its middle value instead of its start")


def test_a_move_whose_spec_is_gone_is_reverted_but_not_marked(tmp_path, monkeypatch, capsys):
    """A mark says "this was put back". A spec that does not exist was not put back."""
    specs = tmp_path / "lane" / "specs"
    specs.mkdir(parents=True)
    core.write_json(specs / "a.json",
                    {**_covered_spec("scenario-a"), "surface": {"kind": "ipc", "binary": "p"}})
    move = ledger_module.summarize(
        at="t", kind="binary-rebuild", source="s", old=OLD, new=NEW, detail="d",
        coverage_rows=[
            ledger_module.coverage_row("lane/specs/a.json", "cell-a", "v",
                                       [ledger_module.site("fixture",
                                                           "fixture.fingerprint")]),
            ledger_module.coverage_row("lane/specs/gone.json", "cell-b", "v",
                                       [ledger_module.site("fixture",
                                                           "fixture.fingerprint")])])
    ledger_path = tmp_path / "PIN-HISTORY.json"
    core.write_json(ledger_path, {"entries": [move], "updatedAt": "t"})
    monkeypatch.setattr(unpin, "ROOT", tmp_path)
    monkeypatch.setattr(unpin, "HISTORY", ledger_path)

    assert unpin.main(["--write"]) == 0
    report = _report(capsys)

    assert report["pinSitesToChange"] == 1, report
    assert report["specMissing"] == ["lane/specs/gone.json"], report
    assert report["revertedMarked"] == 0, (
        "a move with an unreachable spec was marked reverted: the mark overstates the rollback")
    assert "revertedAt" not in core.read_json(ledger_path)["entries"][0]
