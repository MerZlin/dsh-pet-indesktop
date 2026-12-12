"""The FX4 pin-history input must be the projection of the specs, not a memory exercise.

`make_specs.py --check` builds all thirteen T09-T12 specs and compares them with the files
on disk. The one part of a spec it cannot compute is `pinHistory`, so it reads it from
`eval/lanes/fx4/pin-history.json` -- an *input*, sitting beside the ledger
`repin.py --write` writes. Keeping the two in step was a person's job, and it failed three
times (2026-11-17 15:40, 2026-11-17 18:41, 2026-11-18 04:27): after each re-pin the input
was one move behind, so `--check` reported all thirteen specs as "differs from the
builder" while the specs were the correct record, and the next reader had to decide
whether the specs or the tool were broken.

These tests are the half of the fix that does not depend on remembering a command:

* the input is exactly the projection of the thirteen specs, and canonically rendered;
* the builder reproduces every spec from it (the acceptance command, as a test);
* a lane input that lags by one move -- the exact state the old re-pin left behind --
  turns the builder red, and `repin.py`'s closing step turns it green again while
  reproducing the original file byte for byte;
* a disagreement that is *not* an append is refused instead of silently rewriting
  history.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from eval import harness_identity, pool
from eval.tools import lane_pin_history as lane_history
from eval.tools import repin

REPO = pool.REPO_ROOT
FX4 = REPO / "eval" / "lanes" / "fx4"

_BUILDER = None


def builder():
    """`make_specs.py` loaded by path (fx4 ships no package), with its own `fx_specs`."""
    global _BUILDER
    if _BUILDER is None:
        spec = importlib.util.spec_from_file_location("fx4_make_specs_under_test",
                                                      FX4 / "make_specs.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _BUILDER = module
    return _BUILDER


def _write(tmp_path: Path, lane: dict) -> Path:
    path = tmp_path / "pin-history.json"
    path.write_text(lane_history.render(lane), encoding="utf-8")
    return path


def _lagging_input(tmp_path: Path) -> tuple:
    """`(copy of the input one move short, the move that was dropped)`, in `tmp_path`."""
    lane = lane_history.read_input()
    if not lane.get("moves"):
        pytest.skip("the lane's input holds no moves, so there is nothing to fall behind")
    dropped = lane["moves"][-1]
    lane["moves"] = lane["moves"][:-1]
    return _write(tmp_path, lane), dropped


def test_the_input_is_the_projection_of_the_specs():
    problems = lane_history.projection_problems()
    assert not problems, "the lane's pin-history input is not what its specs carry:\n" + \
        "\n".join(problems)


def test_the_input_is_canonically_rendered():
    """One canonical spelling, so the next append cannot be ambiguous."""
    text = lane_history.INPUT.read_text(encoding="utf-8")
    assert lane_history.render(lane_history.read_input()) == text


def test_the_builder_reproduces_all_thirteen_specs():
    completed = subprocess.run(
        [sys.executable, str(FX4 / "make_specs.py"), "--check"], cwd=str(REPO),
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-3000:]
    assert "specs match the builder: 13 file(s)" in completed.stdout


def test_a_lagging_input_turns_the_builder_red(tmp_path, monkeypatch, capsys):
    """The guard: the state three re-pins left behind must be a failure, not a shrug."""
    lagging, dropped = _lagging_input(tmp_path)
    module = builder()
    monkeypatch.setattr(module.fx_specs, "HISTORY", lagging)
    monkeypatch.setattr(sys, "argv", ["make_specs.py", "--check"])
    assert module.main() == 1
    red = [line for line in capsys.readouterr().out.splitlines()
           if "differs from the builder" in line]
    assert len(red) == 13, red
    assert dropped["new"] not in "\n".join(red)  # the report is about specs, not the move


def test_a_lagging_input_is_named_by_the_projection():
    lane = lane_history.read_input()
    dropped = lane["moves"][-1]
    lagging = {**lane, "moves": lane["moves"][:-1]}
    problems = lane_history.projection_problems(lagging)
    assert problems, "a one-move-short input was reported as consistent"
    assert any("missing from the lane input" in problem for problem in problems), problems
    assert any(dropped["old"] in problem and dropped["new"] in problem
               for problem in problems), problems


def test_repin_closes_the_loop_and_reproduces_the_input_byte_for_byte(tmp_path, monkeypatch):
    """`repin.py`'s own closing step, fed the state an old-style re-pin left behind."""
    original = lane_history.INPUT.read_text(encoding="utf-8")
    lagging, dropped = _lagging_input(tmp_path)
    monkeypatch.setattr(lane_history, "INPUT", lagging)
    before = len(lane_history.read_input()["moves"])
    report, ok = repin.close_the_lane_loop()
    assert report["specsCheck"] == "green", report
    assert ok, report
    gained = lane_history.derived_moves()[before:]
    expected = []
    for move in gained:
        row = {key: move[key] for key in ("old", "new", "at", "proof")}
        if move.get("scenarios"):
            row["scenarios"] = move["scenarios"]
        expected.append(row)
    assert report["appended"] == expected
    assert dropped in gained
    assert lagging.read_text(encoding="utf-8") == original


def test_a_second_append_is_a_no_op(tmp_path, monkeypatch):
    lane = lane_history.read_input()
    lagging, _dropped = _lagging_input(tmp_path)
    monkeypatch.setattr(lane_history, "INPUT", lagging)
    lagging_moves = len(lane_history.read_input()["moves"])
    gained = len(lane_history.derived_moves()) - lagging_moves
    assert gained >= 1
    assert len(lane_history.append_new_moves()) == gained
    assert lane_history.append_new_moves() == []
    assert len(lane_history.read_input()["moves"]) == lagging_moves + gained


def test_a_disagreement_that_is_not_an_append_is_refused(tmp_path, monkeypatch):
    """Rewriting history to match the record is `--resync-lane`, never a re-pin side effect."""
    lane = lane_history.read_input()
    if len(lane["moves"]) < 2:
        pytest.skip("the lane's input holds fewer than two moves")
    lane["moves"][1] = {**lane["moves"][1], "at": "1999-01-01T00:00:00"}
    changed = _write(tmp_path, lane)
    monkeypatch.setattr(lane_history, "INPUT", changed)
    with pytest.raises(lane_history.LaneHistoryError):
        lane_history.append_new_moves()
    assert changed.read_text(encoding="utf-8") == lane_history.render(lane)


def test_a_repin_records_one_stamp_for_the_whole_run():
    """`apply_pin` takes the run's stamp: a re-pin is one moment, not thirteen clocks."""
    spec = pool.EVAL_ROOT / "lanes" / "fx4" / "specs" / "T09" / "T09-01-missing-input.json"
    raw = json.loads(spec.read_text(encoding="utf-8"))
    before = raw["fixture"]["fingerprint"]
    moved = "sha256:" + "0" * 64
    row = {"what": "fixture", "pinned": before, "actual": moved,
           "digestVersion": "h0b-tree-0"}
    history = {"kind": "binary-rebuild", "detail": "recorded for this test"}
    assert repin.apply_pin(raw, row, history, "2026-11-18T00:00:00") == [
        {"what": "fixture", "path": "fixture.fingerprint"}]
    assert raw["fixture"]["fingerprint"] == moved
    recorded = raw["pinHistory"][-1]
    assert recorded["at"] == "2026-11-18T00:00:00"
    assert (recorded["old"], recorded["new"], recorded["proof"]) == \
        (before, moved, "binary-rebuild")


def test_the_builder_inherits_the_binary_identity_instead_of_re_pinning_it():
    """`surface.binary`/`binaryFingerprint` belong to `repin.py`, not to this builder.

    The runner-up defect (2026-11-23): the builder re-hashed the harness binary and, under
    `PET_HARNESS_BIN`, re-spelled the path too -- so the closing `make_specs.py --check`
    that `repin.py --write` runs went red the moment the pin was moved to a build that
    lives outside `target/debug`. These two assertions are the rule: what the spec says
    stays, with or without an entry.
    """
    specs = builder().fx_specs
    for path in sorted(specs.SPECS.rglob("*.json")):
        on_disk = json.loads(path.read_text(encoding="utf-8"))["surface"]
        built = specs.spec_for(path.parent.name, path.stem)["surface"]
        for field in ("binary", "binaryFingerprint"):
            assert built[field] == on_disk[field], (
                f"{path.name}: the builder re-derived surface.{field} "
                f"({on_disk[field]} -> {built[field]}); repin owns it")


def test_the_builder_does_not_follow_the_entry_when_it_spells_the_binary(tmp_path):
    """With `PET_HARNESS_BIN` pointing elsewhere, the built surface must not move."""
    fake = tmp_path / "elsewhere" / "pet-harness.exe"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"MZ" + b"\0" * 510)
    script = tmp_path / "build.py"
    script.write_text(
        "import importlib.util, json, sys\n"
        f"fx4 = {str(FX4)!r}\n"
        "sys.path.insert(0, fx4); sys.path.insert(0, fx4 + '/../h0b')\n"
        "spec = importlib.util.spec_from_file_location('b', fx4 + '/make_specs.py')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps({p.parent.name + '/' + p.stem:\n"
        "                  m.fx_specs.spec_for(p.parent.name, p.stem)['surface']\n"
        "                  for p in sorted(m.fx_specs.SPECS.rglob('*.json'))}))\n",
        encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8",
        timeout=600, cwd=str(REPO),
        env={**os.environ, "PYTHONPATH": str(REPO),
             harness_identity.ENV_VAR: str(fake)})
    assert completed.returncode == 0, completed.stderr[-1200:]
    built = json.loads(completed.stdout)
    assert built, "the builder produced no specs"
    for label, surface in built.items():
        scenario, sample = label.split("/")
        on_disk = json.loads((FX4 / "specs" / scenario / f"{sample}.json")
                             .read_text(encoding="utf-8"))["surface"]
        assert surface["binary"] == on_disk["binary"], label
        assert surface["binaryFingerprint"] == on_disk["binaryFingerprint"], label
