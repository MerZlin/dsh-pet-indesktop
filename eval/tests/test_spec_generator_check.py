"""`make_specs.py --check` in the two lanes whose generators can move pins they do not own.

Why the gate exists
-------------------
Both generators used to rewrite everything they generate, unconditionally, whether or not
the bytes moved: `h0b` rewrote all 67 specs on every run (only the mtimes changed, so nothing
on disk told "current" and "somebody ran the generator" apart), and `fx3` dropped
`pinHistory` and adopted a different binary pin for the blocked sample while doing it. Both
are fixed by inheriting those fields from the file being overwritten; `--check` is what stops
the next edit from undoing that quietly.

Two traps this file is built around
-----------------------------------
* **The serialisation, not `json.dumps`.** Both lanes write through `write_json`, which opens
  the file in text mode, so on Windows every newline lands on disk as CRLF. A `--check` that
  compared `json.dumps(...).encode()` would call all 67 specs changed on a tree where nothing
  moved, so the gate renders through the writer itself (into a scratch directory) and compares
  those bytes -- which is what `test_the_clean_tree_passes` holds it to.
* **The experiments corrupt a copy.** `--check` must write nothing, but the corruptions below
  are exactly the ones a buggy gate would "repair", so every one of them happens in
  `tmp_path` and `the_real_trees_are_never_written` hashes both lanes before and after.

What "drift" means here, precisely
----------------------------------
The gate answers the question a write would answer: *would these bytes change?* A hand edit
*inside* a value the generator inherits from the same file (`pinHistory`, the binary pin) is
therefore not drift -- a write would faithfully keep it -- while a generator that stops
inheriting one is, and both classes are named in the report so a reader does not have to spot
a digest inside sixty lines of JSON.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from eval import harness_identity, pool

H0B = pool.LANES / "h0b"
H0B_SPECS = H0B / "specs"
H0B_MAKE = H0B / "make_specs.py"
FX3 = pool.LANES / "fx3"
FX3_SPECS = FX3 / "specs"
FX3_MAKE = FX3 / "fixturegen" / "make_specs.py"
FX3_PLAN = FX3 / "plan.json"

#: What each lane generates today. Pinned so a generator that silently stops producing a
#: group cannot pass a `--check` that compares a smaller set to itself.
EXPECTED = {H0B_MAKE: 67, FX3_MAKE: 12}
SCRIPTS = [pytest.param(H0B_MAKE, id="h0b"), pytest.param(FX3_MAKE, id="fx3")]

ZERO_DIGEST = "sha256:" + "0" * 64


def _load(name: str, path: Path):
    """A lane generator, loaded by path: neither lane ships a package."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def h0b():
    return _load("h0b_make_specs_check_under_test", H0B / "make_specs.py")


@pytest.fixture(scope="module")
def fx3():
    return _load("fx3_make_specs_check_under_test", FX3 / "fixturegen" / "make_specs.py")


def _tree_state() -> dict:
    """Every spec and the plan by content *and* mtime: "the tree did not move" means both.

    The mtime is here because the original regression was measured that way -- 67 files
    rewritten, every timestamp new, most of them byte-identical.
    """
    state = {}
    for name, root in (("h0b/specs", H0B_SPECS), ("fx3/specs", FX3_SPECS)):
        for path in sorted(root.rglob("*.json")):
            state[f"{name}/{path.relative_to(root).as_posix()}"] = (
                hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
    state["fx3/plan.json"] = (hashlib.sha256(FX3_PLAN.read_bytes()).hexdigest(),
                              FX3_PLAN.stat().st_mtime_ns)
    return state


@pytest.fixture(autouse=True, scope="module")
def the_real_trees_are_never_written():
    """No experiment here may reach the lane trees: they are the users' working state."""
    before = _tree_state()
    yield
    after = _tree_state()
    assert after == before, (
        "these tests must leave the lane trees byte-identical (content and mtime); "
        f"{sorted(set(after) - set(before))} appeared and "
        f"{[key for key in before if after.get(key) != before[key]]} changed")


def _copy(specs: Path, target: Path) -> Path:
    """A writable copy of a lane's `specs/`: every corruption below happens in one of these."""
    shutil.copytree(specs, target)
    return target


def _rewrite(path: Path, edit) -> dict:
    """Corrupt one spec file the way a human would: load it, change it, write it back."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    edit(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _with_ledger(specs: Path) -> str:
    """A spec (relative posix path) whose `pinHistory` has entries, so emptying it is visible."""
    for path in sorted(specs.rglob("*.json")):
        if (json.loads(path.read_text(encoding="utf-8")).get("pinHistory") or []):
            return path.relative_to(specs).as_posix()
    raise AssertionError(f"no spec under {specs} carries a pin ledger; nothing to corrupt")


def _binary_sourced(specs: Path) -> str:
    """A spec whose `fixture.fingerprint` pins the harness binary itself."""
    for path in sorted(specs.rglob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        source = (payload.get("fixture") or {}).get("source")
        if source and harness_identity.is_binary(source):
            return path.relative_to(specs).as_posix()
    raise AssertionError(f"no spec under {specs} pins the binary as its fixture")


def _point_h0b_at(h0b, monkeypatch, target: Path) -> None:
    """Make the h0b generator read *and* write `target` instead of `eval/lanes/h0b/specs`.

    Both halves move together on purpose: the builders inherit `pinHistory` and the binary pin
    from the file they are about to overwrite, so redirecting only one of them would compare a
    spec against a pin inherited from a different directory -- a bug the gate is supposed to
    catch, not to be tested through.
    """
    monkeypatch.setattr(sys.modules["spec_factory"], "SPECS", target)
    monkeypatch.setattr(h0b, "SPECS", target)


# --------------------------------------------------------------- a clean tree is silent
@pytest.mark.parametrize("script", SCRIPTS)
def test_the_clean_tree_passes(script, tmp_path):
    """Exit 0, one confirmation line, and nothing written -- run from an unrelated directory.

    A subprocess on purpose: this is the command a batch would gate on, and it has to work
    without pytest's import state or the repo as the working directory.
    """
    completed = subprocess.run([sys.executable, str(script), "--check"], cwd=str(tmp_path),
                               capture_output=True, text=True, encoding="utf-8",
                               timeout=600, check=False)

    assert completed.returncode == 0, (
        f"{script.name} --check failed on a clean tree\n"
        f"stdout={completed.stdout[-1200:]}\nstderr={completed.stderr[-800:]}")
    assert f"specs match the builder: {EXPECTED[script]} file(s)" in completed.stdout, (
        completed.stdout[-800:])


# --------------------------------------------------------- the ledger is repin's, not ours
def test_an_emptied_pin_ledger_is_reported(h0b, monkeypatch, tmp_path, capsys):
    """`pinHistory: []` on disk is a file a write would change: name it, change nothing."""
    copy = _copy(H0B_SPECS, tmp_path / "specs")
    victim = _with_ledger(copy)

    def empty(payload):
        payload["pinHistory"] = []

    _rewrite(copy / victim, empty)
    before = (copy / victim).read_bytes()
    _point_h0b_at(h0b, monkeypatch, copy)

    assert h0b.main(["--check"]) == 1
    report = capsys.readouterr().out

    assert victim in report, f"the report does not name {victim}: {report}"
    assert "pin ledger" in report, report
    assert "1 of" in report, report
    assert (copy / victim).read_bytes() == before, "--check wrote into the tree it checked"


# ------------------------------------------------------------ the binary pin, named as such
def test_a_moved_binary_pin_says_it_is_the_binary_pin(h0b, monkeypatch, tmp_path, capsys):
    """A wrong digest in a pin of the binary must read as *the build moved*, not as a diff."""
    copy = _copy(H0B_SPECS, tmp_path / "specs")
    victim = _binary_sourced(copy)

    def corrupt(payload):
        payload["fixture"]["fingerprint"] = ZERO_DIGEST

    _rewrite(copy / victim, corrupt)
    _point_h0b_at(h0b, monkeypatch, copy)

    assert h0b.main(["--check"]) == 1
    report = capsys.readouterr().out

    assert victim in report and "fixture/fingerprint" in report, report
    assert "the binary pin would be swapped" in report, report


def test_a_generator_that_swaps_the_binary_pin_is_refused(h0b, monkeypatch, capsys,
                                                          tmp_path_factory):
    """The regression, simulated: inheritance broken, so 35 specs claim an unjustified build.

    What has to come out is the class ("the binary pin would be swapped") on the specs that
    carry the pin, not 35 anonymous byte differences.
    """
    copy = _copy(H0B_SPECS, tmp_path_factory.mktemp("h0b-broken") / "specs")
    _point_h0b_at(h0b, monkeypatch, copy)
    spec_factory = sys.modules["spec_factory"]
    inherit = spec_factory._binary_pin

    def swapped(declared, scenario, sample):
        pin = inherit(declared, scenario, sample)
        if pin:
            pin["binaryFingerprint"] = ZERO_DIGEST
        return pin

    monkeypatch.setattr(spec_factory, "_binary_pin", swapped)

    assert h0b.main(["--check"]) == 1
    report = capsys.readouterr().out

    assert "the binary pin would be swapped" in report, report
    assert "CAP/CAP-A-allow-exec.json" in report, (
        f"the harness-run specs are the ones that carry the pin: {report[:800]}")


# ------------------------------------------------------------ fx3: the ledger and the pin
def test_fx3_names_a_spec_whose_ledger_would_be_reinvented(fx3, monkeypatch, tmp_path, capsys):
    """An `fx3` spec with no ledger key gets `"pinHistory": []` written back into it.

    Emptying the ledger in the *file* is not drift for this lane (the generator inherits what
    it finds, and `[]` is a legitimate "never re-pinned"), so the corruption is the one that
    must be caught: a file whose ledger is *gone*, which a write would silently restore.
    """
    copy = _copy(FX3_SPECS, tmp_path / "specs")
    victim = _with_ledger(copy)

    def drop(payload):
        payload.pop("pinHistory", None)

    _rewrite(copy / victim, drop)
    before = (copy / victim).read_bytes()
    monkeypatch.setattr(fx3, "SPECS", copy)

    assert fx3.main(["--check"]) == 1
    report = capsys.readouterr().out

    assert victim in report, f"the report does not name {victim}: {report}"
    assert "pin ledger" in report, report
    assert (copy / victim).read_bytes() == before, "--check wrote into the tree it checked"


def test_fx3_refuses_a_generator_that_swaps_the_blocked_pins(fx3, monkeypatch, tmp_path,
                                                             capsys):
    """`T08-S4` is never run, so its pin is checked by nobody else: the gate must say so."""
    copy = _copy(FX3_SPECS, tmp_path / "specs")
    blocked = "T08/T08-S4-search-discovery.json"
    monkeypatch.setattr(fx3, "SPECS", copy)
    inherit = fx3.binary_fields

    def swapped(scenario, sample):
        fields = inherit(scenario, sample)
        fields["binaryFingerprint"] = "0" * 64
        return fields

    monkeypatch.setattr(fx3, "binary_fields", swapped)

    assert fx3.main(["--check"]) == 1
    report = capsys.readouterr().out

    assert blocked in report, report
    assert "executionSurface/binaryFingerprint" in report, report
    assert "the binary pin would be swapped" in report, report


def test_fx3_does_not_call_a_hand_edited_inherited_pin_drift(fx3, monkeypatch, tmp_path,
                                                             capsys):
    """The other half of the contract, pinned so nobody "fixes" the gate into a re-derivation.

    `pinHistory` and the binary pin are `eval/tools/repin.py`'s fields and this generator
    re-emits whatever it finds, so a write would keep a hand-edited value. A gate that
    reported this as drift would go red on every legitimate re-pin and teach the batch to
    ignore it; what refuses a pin that no longer describes the binary is the plan's own check
    (`refresh_plan.py --check`, `pinnedBinary`).
    """
    copy = _copy(FX3_SPECS, tmp_path / "specs")
    victim = "T08/T08-S4-search-discovery.json"

    def corrupt(payload):
        payload["executionSurface"]["binaryFingerprint"] = "0" * 64

    _rewrite(copy / victim, corrupt)
    monkeypatch.setattr(fx3, "SPECS", copy)

    assert fx3.main(["--check"]) == 0
    assert "specs match the builder" in capsys.readouterr().out


# ------------------------------------------------------------------- nothing escapes
def test_a_write_lands_the_bytes_the_gate_compared(h0b, monkeypatch, tmp_path, capsys):
    """`--check` and the write take the same path, so a write on a current tree is a no-op."""
    copy = _copy(H0B_SPECS, tmp_path / "specs")
    before = {path.relative_to(copy).as_posix(): path.read_bytes()
              for path in copy.rglob("*.json")}
    _point_h0b_at(h0b, monkeypatch, copy)

    assert h0b.main([]) == 0
    assert "wrote 67 specs" in capsys.readouterr().out

    after = {path.relative_to(copy).as_posix(): path.read_bytes()
             for path in copy.rglob("*.json")}
    assert after == before, "a write on a current tree rewrote spec(s) it had just compared"


def test_the_fx3_write_lands_the_bytes_the_gate_compared(fx3, monkeypatch, tmp_path, capsys):
    """Same question for the lane whose write also derives `plan.json`."""
    copy = _copy(FX3_SPECS, tmp_path / "specs")
    before = {path.relative_to(copy).as_posix(): path.read_bytes()
              for path in copy.rglob("*.json")}
    monkeypatch.setattr(fx3, "SPECS", copy)
    monkeypatch.setattr(fx3, "FX3", tmp_path)  # plan.json is derived too: keep it in the copy

    assert fx3.main([]) == 0
    capsys.readouterr()

    after = {path.relative_to(copy).as_posix(): path.read_bytes()
             for path in copy.rglob("*.json")}
    assert after == before, "a write on a current tree rewrote spec(s) it had just compared"
    assert (tmp_path / "plan.json").is_file(), "the write must still derive the plan"


def test_check_never_writes_to_the_lane_it_checks(tmp_path):
    """Both gates over the real trees, before and after: content and mtime, nothing moves."""
    before = _tree_state()
    for script in (H0B_MAKE, FX3_MAKE):
        completed = subprocess.run([sys.executable, str(script), "--check"], cwd=str(tmp_path),
                                   capture_output=True, text=True, encoding="utf-8",
                               timeout=600, check=False)
        assert completed.returncode == 0, completed.stdout[-800:]
    assert _tree_state() == before
