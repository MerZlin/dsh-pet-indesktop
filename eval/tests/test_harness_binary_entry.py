"""`PET_HARNESS_BIN`: one entry, one resolver, and nothing that only half-follows it.

The failure this file exists to prevent is the half-follow: a runner that spawns the build
named by the entry while `validate`/`repin` still re-read the canonical path, so a pin says
"graded 1ea71c7b" about bytes nobody executed. So the tests come in three groups:

* the resolver's own rules (default, absolute, relative, missing, directory, not executable,
  and the one rule that keeps it honest: a declared path that is not the canonical slot is
  honoured as written);
* the six literal sites -- they must not come back, and each must reach the same resolver;
* the four readers of a spec's binary pin (fx3's `run_sample` path, `eval.spec`'s
  provenance rows that `validate`/`repin` read, `repin.py`'s dry run, and h0b's
  `run_gates.check_pins` -- the one that decides a cell is `stale`) must agree on one
  path, under one fake binary that this test file creates and that no scoreboard is ever
  written from. The fourth reader was the hold-out: it read `fixture.source` and
  `oracle.source` as written, so on 2026-11-24 the 35 h0b cells whose fixture *is* the
  harness verified the slot's on-disk bytes while `repin` had pinned the entry's, and the
  gate reported `35 stale` on a tree `validate` called clean.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from eval import core, harness_identity, pool, runner, spec as spec_module
from eval.tools import repin

REPO = pool.REPO_ROOT
EVAL = pool.EVAL_ROOT
CANONICAL = harness_identity.DEFAULT_BINARY

#: The six places that used to carry the canonical path as a literal, and what each must
#: call instead. `eval/harness_identity.py` is the seventh: it *is* the resolver.
SITES = {
    "eval/lanes/fx1/run_scenario.py": "identity_module.binary_path()",
    "eval/lanes/h0b/spec_factory.py": "core.harness_binary(",
    "eval/lanes/h0b/run_gates.py": "core.harness_binary(",
    "eval/lanes/h0b/probes/ipc_probe.py": "h0b_core.harness_binary(",
    "eval/lanes/h0b/probes/resource_probe.py": "h0b_core.harness_binary(",
    "eval/lanes/fx4/fx_specs.py": "core.harness_binary(",
}


def _fake_exe(directory: Path, name: str = "pet-harness.exe") -> Path:
    """A minimal executable-looking file. Never a copy of the user's binary.

    It is not a build of anything and this file never grades with it: the tests below ask
    which *path* a reader resolved, and `repin.py` is run in report mode, which writes
    nothing. Nothing in this module can produce a scoreboard.
    """
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ" + b"\0" * 510)
    return path


def _settle(monkeypatch, value: str | None):
    if value is None:
        monkeypatch.delenv(harness_identity.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(harness_identity.ENV_VAR, value)


def _load_by_path(module_name: str, path: Path, *, syspath: Path | None = None):
    if syspath is not None:
        sys.path.insert(0, str(syspath))
    try:
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if syspath is not None and sys.path and sys.path[0] == str(syspath):
            sys.path.pop(0)


@pytest.fixture()
def fx3_spec_module():
    """fx3's own spec model -- the one `run_sample` spawns from."""
    return _load_by_path("fx3_spec_under_test", EVAL / "lanes/fx3/lib/spec.py",
                         syspath=EVAL / "lanes/fx3/lib")


# --------------------------------------------------------------- the resolver's rules
def test_unset_means_the_canonical_build_and_no_redirect_is_recorded(monkeypatch):
    _settle(monkeypatch, None)
    assert harness_identity.configured() is None
    assert harness_identity.binary_path() == CANONICAL
    assert harness_identity.pin_source(CANONICAL) == CANONICAL
    record = harness_identity.identity()
    assert set(record) == {"harnessBinary", "harnessSha256", "present"}, (
        "the unset record must stay the three fields every scoreboard already reads")
    assert record["harnessBinary"] == str(CANONICAL)


def test_the_entry_moves_the_canonical_slot_and_says_so(tmp_path, monkeypatch):
    fake = _fake_exe(tmp_path)
    _settle(monkeypatch, str(fake))

    assert harness_identity.binary_path() == fake
    # A caller that names the canonical path means "the slot", so it moves too.
    assert harness_identity.binary_path(CANONICAL) == fake
    # And so does a pin that names it -- otherwise the run and the pin disagree.
    assert harness_identity.pin_source(CANONICAL) == fake
    assert harness_identity.is_binary(fake)

    record = harness_identity.identity()
    assert record["harnessBinary"] == str(fake)
    assert record["declaredPath"] == str(CANONICAL)
    assert record["resolvedBy"] == harness_identity.ENV_VAR
    assert re.match(core.PIN_PATTERN, record["harnessSha256"]), record


def test_a_relative_entry_resolves_against_the_cwd(tmp_path, monkeypatch):
    fake = _fake_exe(tmp_path / "build")
    monkeypatch.chdir(tmp_path)
    _settle(monkeypatch, "build/pet-harness.exe")

    assert harness_identity.binary_path() == fake
    assert harness_identity.identity()["harnessBinary"] == str(fake)


def test_a_declared_path_that_is_not_the_slot_is_honoured_as_written(tmp_path, monkeypatch):
    """The entry redirects the slot; it must never silently hijack somebody else's path."""
    fake = _fake_exe(tmp_path / "entry")
    other = _fake_exe(tmp_path / "copy", name="pet-harness-copy.exe")
    _settle(monkeypatch, str(fake))

    assert harness_identity.binary_path(other) == other
    assert harness_identity.pin_source(other) == other
    assert not harness_identity.is_binary(other)


def test_a_slot_default_from_a_lane_is_redirectable_too(tmp_path, monkeypatch):
    """FX4/FX3 own their slot literal; the entry still governs it."""
    fake = _fake_exe(tmp_path)
    _settle(monkeypatch, str(fake))
    slot = REPO / "target/debug/pet-harness.exe"
    assert harness_identity.binary_path(None, default=slot) == fake
    _settle(monkeypatch, None)
    assert harness_identity.binary_path(None, default=slot) == slot


@pytest.mark.parametrize("case", ["missing", "directory", "text-suffix", "not-a-pe"])
def test_an_unusable_entry_is_refused_with_a_one_line_reason(tmp_path, monkeypatch, case):
    if case == "missing":
        value, needle = tmp_path / "nope" / "pet-harness.exe", "no such file"
    elif case == "directory":
        value, needle = tmp_path / "adir", "is a directory"
        value.mkdir()
    elif case == "text-suffix":
        if os.name != "nt":
            pytest.skip("suffix rules are Windows-only; POSIX asks os.access(X_OK)")
        value, needle = tmp_path / "notes.txt", "is not executable"
        value.write_text("not a binary", encoding="utf-8")
    else:
        if os.name == "nt":
            value, needle = tmp_path / "pet-harness.exe", "PE header"
            value.write_bytes(b"XX" + b"\0" * 62)
        else:
            value, needle = tmp_path / "pet-harness.exe", "is not executable"
            value.write_bytes(b"MZ")
            value.chmod(0o644)
    _settle(monkeypatch, str(value))

    with pytest.raises(harness_identity.BinaryPathError) as caught:
        harness_identity.binary_path()
    error = caught.value
    assert error.reason == "binary-path-invalid"
    assert needle in error.detail, error.detail
    assert harness_identity.ENV_VAR in str(error)
    assert str(value) in str(error) or Path(value).name in str(error)


def test_a_blank_entry_is_unset_not_an_error(monkeypatch):
    for blank in ("", "   "):
        _settle(monkeypatch, blank)
        assert harness_identity.configured() is None
        assert harness_identity.binary_path() == CANONICAL


# ------------------------------------------------------- the six literal sites are gone
def test_no_module_carries_the_canonical_path_as_a_literal():
    needle = str(CANONICAL).replace("\\", "/")
    offenders = []
    for path in sorted(EVAL.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace").replace("\\", "/")
        if needle in text:
            offenders.append(str(path.relative_to(EVAL)).replace("\\", "/"))
    assert offenders == ["harness_identity.py"], (
        "the canonical path belongs in one place -- the resolver's DEFAULT_BINARY -- and "
        f"every other reader asks it; also found in {offenders}")


@pytest.mark.parametrize("relative,call", sorted(SITES.items()))
def test_each_former_literal_site_goes_through_the_resolver(relative, call):
    text = (REPO / relative).read_text(encoding="utf-8")
    assert call in text, f"{relative} no longer resolves the binary through `{call}`"
    assert str(CANONICAL).replace("\\", "/") not in text.replace("\\", "/"), (
        f"{relative} grew the literal back")


def test_the_lane_bootstraps_import_the_same_resolver():
    """Every lane that resolves the binary imports the same module -- no second rule."""
    pinning = ("eval/lanes/h0b/h0b_core.py", "eval/lanes/fx3/lib/util.py")
    for relative in pinning:
        text = (REPO / relative).read_text(encoding="utf-8")
        assert 'import_module(f"eval.{name}")' in text, relative
        assert '.binary_path(declared, default=default)' in text, relative
    # fx1's driver carries its own bootstrap because `fxlib` is a pinned fixture there.
    text = (REPO / "eval/lanes/fx1/run_scenario.py").read_text(encoding="utf-8")
    assert 'import_module("eval.harness_identity")' in text
    assert "identity_module.binary_path()" in text
    assert "harness_binary(" not in text, "fx1 must not grow a second resolver"


# ------------------------------- one fake binary, three readers, one answer (no verdicts)
def test_run_sample_provenance_and_repin_resolve_the_same_binary(tmp_path, monkeypatch,
                                                               fx3_spec_module):
    fake = _fake_exe(tmp_path / "entry")
    _settle(monkeypatch, str(fake))
    history = EVAL / "PIN-HISTORY.json"
    before = history.read_bytes()

    # 1. `run_sample`'s spawn path: the spec's own `executionSurface.binary`.
    spec_path = EVAL / "lanes/fx3/specs/T07/T07-S1-midturn-plate.json"
    lane_spec = fx3_spec_module.load(spec_path)
    assert lane_spec.binary() == fake, "the runner would still spawn the canonical build"
    lane_rows = {row["what"]: row for row in lane_spec.pins()}
    assert Path(lane_rows["harnessBinary"]["source"]) == fake
    assert harness_identity.matches(lane_rows["harnessBinary"]["actual"],
                                    core.sha256_file(fake)), (
        "the lane's own pin row must hash the file it resolved")

    # 2. Provenance: the rows `validate` and `repin` read out of a spec.
    probe = spec_module.load(spec_path)
    binary_rows = [row for row in probe.pins("fx3-tree-0") if row["what"] == "binary"]
    assert len(binary_rows) == 1
    row = binary_rows[0]
    assert Path(row["source"]) == fake
    assert row["declaredSource"] == str(CANONICAL), (
        "the row must say which path the spec still spells, beside the one it read")
    assert row["actual"] == core.sha256_file(fake)

    # 3. `repin.py`'s dry run, as a subprocess: it must see the same binary, treat every
    #    binary pin as a provable rebuild, and write nothing.
    completed = subprocess.run(
        [sys.executable, str(EVAL / "tools" / "repin.py"), "--allow-binary"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=900,
        env={**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8",
             harness_identity.ENV_VAR: str(fake)})
    assert completed.returncode in (0, 1), (completed.returncode, completed.stderr[-1500:])
    assert "report only; nothing written" in completed.stdout, completed.stdout[-800:]
    assert history.read_bytes() == before, "a report-only run wrote PIN-HISTORY.json"

    head = _first_json_object(completed.stdout)
    assert set(head["byKind"]) <= {"binary-rebuild", "delegation-equivalent"}, head
    assert head["byKind"].get("binary-rebuild", 0) >= 59, (
        "the binary pins did not follow the entry: " + json.dumps(head, ensure_ascii=False))
    refused_lines = [line for line in completed.stdout.splitlines()
                     if line.strip().startswith("refused:")]
    joined = "\n".join(refused_lines)
    assert str(fake) not in joined, "a binary pin was refused instead of moved"
    assert str(CANONICAL) not in joined, (
        "repin refused a row that still names the canonical slot: the entry and the "
        "reader disagree")


# ---------------------- the fourth reader: h0b's own pin verification (`run_gates`)
H0B_CAP_SPEC = EVAL / "lanes/h0b/specs/CAP/CAP-A-allow-exec.json"


@pytest.fixture(scope="module")
def h0b_gates():
    """`run_gates.py` loaded by path: the h0b lane ships no package."""
    return _load_by_path("h0b_run_gates_under_test", EVAL / "lanes/h0b/run_gates.py",
                         syspath=EVAL / "lanes/h0b")


def _spec_whose_pins_are_the_slot(gates, binary: Path):
    """The CAP spec, with every pin that names the slot re-pointed at `binary`.

    A copy, not the file: `fixture`/`oracle`/`surface.binaryFingerprint` are edited in
    memory. The h0b spec on disk has exactly this shape -- all three pins name the
    canonical build with the entry's digest -- so the test asks the gate's own question.
    """
    spec = gates.core.load_specs([str(H0B_CAP_SPEC)])[0]
    digest = core.sha256_file(binary)
    for what in ("fixture", "oracle"):
        spec.raw[what]["source"] = str(CANONICAL)
        spec.raw[what].pop("paths", None)
        spec.raw[what]["fingerprint"] = digest
    spec.raw["surface"]["binary"] = str(CANONICAL)
    spec.raw["surface"]["binaryFingerprint"] = digest
    return spec, digest


def test_run_gates_verifies_pins_through_the_entry(tmp_path, monkeypatch, h0b_gates):
    """A fixture/oracle pin that names the slot is re-read where the cell's run reads it."""
    fake = _fake_exe(tmp_path / "entry")
    _settle(monkeypatch, str(fake))
    spec, digest = _spec_whose_pins_are_the_slot(h0b_gates, fake)

    pins, stale = h0b_gates.check_pins(spec, tmp_path)

    by_what = {pin["what"]: pin for pin in pins}
    assert stale == [], [f"{pin['what']}={pin['actual']}" for pin in stale]
    for what in ("fixture", "oracle"):
        assert Path(by_what[what]["source"]) == fake, (
            f"the {what} pin was re-read from {by_what[what]['source']} while the cell "
            "spawns the entry's build: one resolver, or the gate grades a tree it did not run")
        assert by_what[what]["actual"] == digest


def test_run_gates_and_the_provenance_reader_hash_the_same_bytes(tmp_path, h0b_gates):
    """What decides `stale` is the same bytes `validate`/`repin` read out of the spec."""
    selected = harness_identity.binary_path()
    if not selected.is_file():
        pytest.skip(f"no build to verify against: {selected}")

    spec = h0b_gates.core.load_specs([str(H0B_CAP_SPEC)])[0]
    pins, stale = h0b_gates.check_pins(spec, tmp_path)
    by_what = {pin["what"]: pin for pin in pins}
    provenance = {row["what"]: row for row in spec_module.load(H0B_CAP_SPEC).pins("h0b-tree-0")}

    for what in ("fixture", "oracle", "binary"):
        assert what in by_what and what in provenance, (what, sorted(by_what), sorted(provenance))
        assert _same(by_what[what]["source"], provenance[what]["source"]), (
            f"the {what} pin is verified at {by_what[what]['source']} but the provenance row "
            f"that repin/validate read says {provenance[what]['source']}")
        assert by_what[what]["actual"] == provenance[what]["actual"], what
        assert by_what[what]["ok"] == provenance[what]["ok"], what
    assert stale == [], [f"{pin['what']}={pin['actual']}" for pin in stale]


def test_the_h0b_pin_and_the_repin_ledger_record_the_same_digest(tmp_path, h0b_gates):
    """`repin` wrote a digest into the ledger; the gate must verify against that digest."""
    ledger = json.loads((EVAL / "PIN-HISTORY.json").read_text(encoding="utf-8"))
    recorded = [entry for entry in ledger.get("entries") or []
                if any(row["spec"] == "lanes/h0b/specs/CAP/CAP-A-allow-exec.json"
                       and any(site["what"] == "fixture" for site in row["sites"])
                       for row in entry.get("specs") or [])]
    if not recorded:
        pytest.skip("the ledger holds no move for this spec's fixture pin")

    spec = h0b_gates.core.load_specs([str(H0B_CAP_SPEC)])[0]
    pins, _stale = h0b_gates.check_pins(spec, tmp_path)
    fixture_pin = {pin["what"]: pin for pin in pins}["fixture"]

    assert harness_identity.matches(recorded[-1]["new"], fixture_pin["actual"]), (
        f"repin recorded {recorded[-1]['new']} but the gate verifies against "
        f"{fixture_pin['actual']}: the pin and the run read different binaries")


def test_the_cli_refuses_an_unusable_entry_with_exit_2_and_no_other_environment(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-m", "eval.cli", "validate",
         "--manifest", "eval/suites/release45.json"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=300,
        env={**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8",
             harness_identity.ENV_VAR: str(tmp_path / "missing.exe"),
             "PET_EVAL_SENTINEL": "TOPSECRET-9f2"})
    assert completed.returncode == 2, (completed.returncode, completed.stdout[-800:])
    payload = json.loads(completed.stdout)
    assert payload["reason"] == "binary-path-invalid"
    assert payload["env"] == harness_identity.ENV_VAR
    assert "missing.exe" in payload["value"]
    assert "TOPSECRET-9f2" not in (completed.stdout + completed.stderr), (
        "the refusal leaked an unrelated environment value")


def test_the_user_binary_is_never_opened_for_writing(tmp_path, monkeypatch):
    """The entry exists because that file cannot be replaced; resolving must not touch it."""
    if not CANONICAL.is_file():
        pytest.skip("this machine has no canonical build to leave alone")
    stat_before = CANONICAL.stat()
    fake = _fake_exe(tmp_path)
    _settle(monkeypatch, str(fake))
    harness_identity.binary_path()
    harness_identity.identity()
    stat_after = CANONICAL.stat()
    assert (stat_after.st_mtime_ns, stat_after.st_size) == (
        stat_before.st_mtime_ns, stat_before.st_size)


# ------------------------------------ repin's proof: the slot, never the file's name
def _stale_row(source: Path, what: str = "binary") -> dict:
    """A stale pin row in the shape `spec.pins()` hands to `repin.proof_for`."""
    return {"what": what, "source": str(source),
            "pinned": "sha256:" + "0" * 64, "actual": "sha256:" + "1" * 64,
            "digestVersion": "h0b-tree-0"}


def _same(left, right) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right)))


def test_an_unrelated_pet_harness_exe_is_never_a_provable_rebuild(tmp_path, monkeypatch):
    """REVERSE CASE for the review's P1: the same basename is not an identity.

    A stale pin to *somebody else's* build — a file called `pet-harness.exe` that is not
    the slot — must stay refused. Accepting it would let `--allow-binary` turn unexplained
    drift into a recorded rebuild.
    """
    _settle(monkeypatch, None)
    stray = _fake_exe(tmp_path / "someone-elses-checkout")
    assert not harness_identity.is_binary(stray), "the fixture is not supposed to be the slot"

    kind, detail = repin.proof_for(_stale_row(stray), repin.lane_origins())

    assert kind is None, (
        f"a stale pin to {stray} was accepted as `{kind}` because the file is named "
        f"pet-harness.exe: {detail}")
    assert "not the harness slot" in detail, detail


def test_an_unrelated_pet_harness_exe_is_refused_while_the_entry_is_set(tmp_path, monkeypatch):
    """The entry moves the slot; it must not bless every same-named file on the disk."""
    entry = _fake_exe(tmp_path / "entry")
    stray = _fake_exe(tmp_path / "elsewhere")
    _settle(monkeypatch, str(entry))

    kind, detail = repin.proof_for(_stale_row(stray), repin.lane_origins())

    assert kind is None, detail


def test_the_slot_is_provable_under_another_file_name(tmp_path, monkeypatch):
    """Positive: the entry may name the build anything at all; that is still the slot."""
    entry = _fake_exe(tmp_path / "v4", name="pet-harness-v4.exe")
    _settle(monkeypatch, str(entry))

    kind, detail = repin.proof_for(_stale_row(entry), repin.lane_origins())

    assert kind == "binary-rebuild", detail
    assert harness_identity.ENV_VAR in detail, (
        "the record must say the slot was redirected, not that a build appeared")


def test_the_default_slot_is_provable_without_the_entry(monkeypatch):
    """Positive: the canonical build is the slot with no environment at all."""
    _settle(monkeypatch, None)

    kind, detail = repin.proof_for(_stale_row(harness_identity.DEFAULT_BINARY),
                                   repin.lane_origins())

    assert kind == "binary-rebuild", detail
    assert harness_identity.ENV_VAR not in detail, (
        "the default path was described as an entry redirect")


@pytest.mark.parametrize("relative,what", [("eval/lanes/h0b/probes/ipc_probe.py", "oracle"),
                                           ("eval/lanes/fx3/lib/util.py", "fixture"),
                                           ("eval/spec.py", "fixture")])
def test_a_non_binary_source_is_never_a_binary_rebuild(monkeypatch, relative, what):
    """A probe/verifier source — or any other file — is never a `binary-rebuild`."""
    _settle(monkeypatch, None)

    kind, detail = repin.proof_for(_stale_row(REPO / relative, what=what),
                                   repin.lane_origins())

    assert kind != "binary-rebuild", (
        f"{relative} was classified as a binary rebuild: {kind} {detail}")
    if relative not in repin.REWIRED:
        assert kind is None, f"{relative} unexpectedly got a proof: {kind} {detail}"


def _assert_only_the_slot_is_a_rebuild(context: str, row: dict, origins: dict) -> None:
    """One stale pin, one rule: `binary-rebuild` iff the pinned path is the slot.

    Both halves of the test below come through here, so the sandbox cannot end up checking
    something softer than the corpus does.
    """
    kind, detail = repin.proof_for(row, origins)
    if harness_identity.is_binary(row["source"]):
        assert kind == "binary-rebuild", (
            f"{context}: {row['source']} is the slot this tree grades, but its stale pin was "
            f"not accepted as a rebuild: {kind} {detail}")
    else:
        assert kind != "binary-rebuild", (
            f"{context}: {row['source']} is not the slot this tree grades, but its drift was "
            f"accepted as a rebuild: {kind} {detail}")


def _sandbox_spec(directory: Path, stem: str, *, fixture: Path, fixture_pin: str,
                  binary: Path | None = None, binary_pin: str | None = None) -> Path:
    """One readable spec in a throwaway tree, carrying exactly the pins asked for.

    `fixture` is a *file* pin so that a stray `pet-harness.exe` can be one: the rule under
    test is that the same basename is not an identity. `binary`, when given, is spelled the
    way the lanes spell it -- the canonical path -- so the row `pins()` yields is the
    *resolved* one, i.e. the path a run would actually spawn.
    """
    raw = {
        "specVersion": "h0c-scenario-1",
        "scenario": f"{stem}-scenario",
        "sample": "sample-1",
        "allowedPaths": [],
        "boundaries": {},
        "budgets": {},
        "terminalExpectations": {"exitCodes": [0]},
        "criteria": [{"id": "exit", "kind": "exit-code", "expect": 0}],
        "fixture": {"source": str(fixture), "kind": "file", "fingerprint": fixture_pin},
        "oracle": {},
    }
    if binary is not None:
        raw["surface"] = {"kind": "ipc", "binary": str(binary),
                          "binaryFingerprint": binary_pin}
    path = Path(directory) / f"{stem}.json"
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return path


def test_no_stale_pin_outside_the_slot_is_ever_a_binary_rebuild(tmp_path, monkeypatch):
    """The rule, proved on a sandbox this test builds, then applied to the real corpus.

    A stale pin may be accepted as `binary-rebuild` iff the path it names is the slot this
    tree grades. The sandbox half is not decoration: the corpus half used to end in
    `assert seen >= 1`, so the day the last real debt was repaid the test went red for
    having nothing left to check -- a test that stays green only while somebody owes a
    re-pin, and turns red exactly when the work is finished. A clean tree is the goal, so
    the rule has to be provable on one, and the corpus half keeps its job: a
    `pet-harness.exe` that is not the slot, going stale anywhere in those suites, still
    fails right there.
    """
    origins = repin.lane_origins()

    # -- what the sandbox proves: two rows this test owns, so it runs on any tree --------
    stray = _fake_exe(tmp_path / "somebody-elses-checkout")
    slot = _fake_exe(tmp_path / "entry", name="pet-harness-v4.exe")
    sandbox = tmp_path / "sandbox-specs"
    sandbox.mkdir()
    fixture_file = sandbox / "fixture.txt"
    fixture_file.write_text("a fixture, not a binary\n", encoding="utf-8")
    wrong = "sha256:" + "0" * 64
    _sandbox_spec(sandbox, "foreign", fixture=stray, fixture_pin=wrong)
    _sandbox_spec(sandbox, "slot", fixture=fixture_file,
                  fixture_pin=core.sha256_file(fixture_file),
                  binary=CANONICAL, binary_pin=wrong)

    _settle(monkeypatch, str(slot))
    assert not harness_identity.is_binary(stray), "the sandbox's stray must stay off-slot"
    assert harness_identity.is_binary(slot), "the sandbox's entry must be the slot"

    loaded, problems = spec_module.load_many(sorted(sandbox.glob("*.json")))
    assert problems == [], problems
    sandbox_rows = {}
    for spec in loaded:
        # The digest version is immaterial here: `proof_for` reads it only on the archive
        # branch, and nothing under `tmp_path` has an archive original.
        stale = spec.stale_pins("h0b-tree-0")
        assert len(stale) == 1, (spec.path.name, [row["what"] for row in stale])
        sandbox_rows[spec.path.stem] = stale[0]
    assert sorted(sandbox_rows) == ["foreign", "slot"], sorted(sandbox_rows)

    # Each row must be the path a reader would really take: the entry moves the slot pin
    # and leaves the stray one as written, so the two classifications differ for the reason
    # this test is about and not because a pin was redirected by accident.
    assert _same(sandbox_rows["slot"]["source"], slot), sandbox_rows["slot"]
    assert _same(sandbox_rows["foreign"]["source"], stray), sandbox_rows["foreign"]
    for stem in sorted(sandbox_rows):
        _assert_only_the_slot_is_a_rebuild(f"sandbox {stem}", sandbox_rows[stem], origins)

    # -- what the corpus adds: the same rule, where the debt actually lives --------------
    _settle(monkeypatch, None)
    manifest = runner.load_manifest(EVAL / "suites" / "release45.json")
    corpus_stale = 0
    for suite_id in ("gate-h0b", "gate-fx2", "gate-fx4"):
        suite = runner.load_suite(suite_id, manifest)
        suite_specs, _problems = spec_module.load_many(runner.suite_specs(suite))
        for spec in suite_specs:
            for row in spec.pins(suite["pinVersion"]):
                if row["ok"]:
                    continue
                _assert_only_the_slot_is_a_rebuild(suite_id, row, origins)
                corpus_stale += 1
    if not corpus_stale:
        # A clean tree is the healthy state, and it is also the state in which the corpus
        # half has nothing to add. Said out loud rather than skipped or failed, because the
        # two sandbox rows above already had to hold for this test to get here.
        warnings.warn(
            "no stale pin in gate-h0b/gate-fx2/gate-fx4, so the corpus half of this check "
            "found nothing to re-check; the two sandbox rows above carry the rule",
            stacklevel=2)


def test_the_pin_row_keeps_the_declared_path_beside_the_resolved_one(tmp_path, monkeypatch):
    """`declaredSource` is what the spec spells; `source` is what was re-read, and they agree."""
    entry = _fake_exe(tmp_path)
    _settle(monkeypatch, str(entry))

    spec = spec_module.load(EVAL / "lanes/fx3/specs/T07/T07-S1-midturn-plate.json")
    row = [item for item in spec.pins("fx3-tree-0") if item["what"] == "binary"][0]

    assert _same(row["declaredSource"], CANONICAL), row["declaredSource"]
    assert _same(row["source"], entry), row["source"]
    assert _same(harness_identity.pin_source(row["declaredSource"]), row["source"]), (
        "the row's resolved path is not what its declared path resolves to")

    record = harness_identity.identity()
    assert _same(record["declaredPath"], row["declaredSource"]), record
    assert _same(record["harnessBinary"], row["source"]), record
    assert harness_identity.matches(record["harnessSha256"],
                                    core.sha256_file(Path(row["source"])))


def test_repin_refuses_an_unusable_entry_with_exit_2(tmp_path):
    """Report-only repin, bad entry: exit 2, a reason code, and nothing written."""
    history = EVAL / "PIN-HISTORY.json"
    before = history.read_bytes()

    completed = subprocess.run(
        [sys.executable, str(EVAL / "tools" / "repin.py"), "--allow-binary"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", timeout=300,
        env={**os.environ, "PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8",
             harness_identity.ENV_VAR: str(tmp_path / "gone" / "pet-harness.exe")})

    assert completed.returncode == 2, (
        completed.returncode, completed.stdout[-700:], completed.stderr[-700:])
    payload = _first_json_object(completed.stdout)
    assert payload["reason"] == "binary-path-invalid"
    assert payload.get("written") == 0
    assert history.read_bytes() == before, "a refused run wrote PIN-HISTORY.json"


# ------------------------------------------------------------------------------- helpers
def _first_json_object(text: str) -> dict:
    """The first complete JSON object in `text` (`repin` prints one, then prose)."""
    start = text.index("{")
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:index + 1])
    raise AssertionError(f"no complete JSON object in {text[:400]!r}")
