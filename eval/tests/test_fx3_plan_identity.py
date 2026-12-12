"""`fx3/plan.json` has to describe the tree it is read against.

The plan is the lane's statement of what it will run: which specs, what they cost, and
which binary they are pinned to. It was hand-maintained by accident -- written once by
`fixturegen/make_specs.py` and never again -- so on 2026-11-18 it still announced the 11-16
build (`b69df70b…`) while the specs pinned `9325d425…` and the binary on disk was a third
digest. Whoever read the plan was told the wrong build, politely and in JSON.

Two things are asserted here, and they are different questions:

* **is the plan current?** — it must equal what `fx3_plan.build()` derives from the specs
  and the binary on disk right now. This goes red the moment either moves, on purpose: the
  fix is one command (`python eval/lanes/fx3/refresh_plan.py`), and a plan that goes stale
  again needs the same one command, exactly like a pin.
* **can a stale plan be graded anyway?** — a plan whose digest disagrees with the bytes on
  disk is reported in the scoreboard (`harnessBinaryMismatch`, `planDrift`) and its value is
  never quoted as the run's identity. A plan that disagrees about *which samples exist* is
  refused outright (exit 3): grading a subset under the full matrix's name is the same sin
  `eval/runner.py` refuses for a short cell matrix.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from eval import harness_identity, pool

REPO = pool.REPO_ROOT
FX3 = REPO / "eval" / "lanes" / "fx3"
PLAN = FX3 / "plan.json"
SPECS = FX3 / "specs"
SELFTEST = FX3 / "selftest.py"

_MODULE = None


def lane_plan():
    """`fx3_plan.py`, loaded by path: fx3 ships no package."""
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("fx3_plan_under_test", FX3 / "fx3_plan.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write(path: Path, payload: dict) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _run_selftest(plan: Path, evidence: Path, only: str = "gates") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SELFTEST), f"--only={only}", f"--plan={plan}",
         f"--evidence={evidence}", "--label-prefix=planted-"],
        cwd=str(FX3), capture_output=True, text=True, encoding="utf-8", timeout=600)


# ------------------------------------------------------------------ is it current?
def test_the_plan_is_what_the_generator_derives_from_the_tree():
    """A stale plan must not be able to sit in the tree looking authoritative."""
    plan = lane_plan()
    on_disk = _read(PLAN)
    derived = plan.build()

    assert on_disk["specs"] == derived["specs"], (
        "plan.json lists different specs than are on disk; "
        "run `python eval/lanes/fx3/refresh_plan.py`")
    assert on_disk["totals"] == derived["totals"], (
        "plan.json's totals are not the sum of the specs on disk; "
        "run `python eval/lanes/fx3/refresh_plan.py`")
    assert on_disk["harnessSha256"] == derived["harnessSha256"], (
        f"plan.json says the binary is {on_disk['harnessSha256']}, it is "
        f"{derived['harnessSha256']}: run `python eval/lanes/fx3/refresh_plan.py`")
    assert on_disk["harnessBinary"] == derived["harnessBinary"]


def test_the_plan_and_the_specs_name_the_same_binary():
    """The slot and resolved plan path must identify the same pinned bytes."""
    plan = _read(PLAN)
    plan_binary = Path(plan["harnessBinary"]).resolve()
    listed = {row["spec"] for row in plan["specs"] if not row.get("blocked")}
    for path in listed:
        raw = _read(Path(path))
        spec_binary = harness_identity.pin_source(raw["executionSurface"]["binary"]).resolve()
        assert spec_binary == plan_binary, (
            f"{Path(path).name} resolves to {spec_binary} but the plan announces {plan_binary}")
        actual = harness_identity.identity(spec_binary)["harnessSha256"]
        assert harness_identity.matches(raw["executionSurface"]["binaryFingerprint"], actual), (
            f"{Path(path).name} pins {raw['executionSurface']['binaryFingerprint']} but "
            f"{spec_binary} hashes to {actual}")


def test_the_plan_records_the_bytes_that_are_on_disk():
    """Whatever else moved, the digest in the file is a digest of a real file."""
    plan = _read(PLAN)
    actual = harness_identity.identity(plan["harnessBinary"])["harnessSha256"]
    assert actual is not None, f"{plan['harnessBinary']} is not on disk"
    assert harness_identity.matches(plan["harnessSha256"], actual)


def test_the_plan_names_the_binary_the_entry_selects():
    """The plan is the lane's record of *the* selected build -- path and digest together.

    `harness_identity.identity()` is the single answer to "which bytes does a run use":
    the default slot, or whatever `PET_HARNESS_BIN` redirects it to. A plan that names any
    other path -- an older `-v4` target, a hand-written literal -- describes a tree nobody
    is grading, and a digest beside it that no file produces cannot be checked at all.
    """
    plan = _read(PLAN)
    selected = harness_identity.identity()

    assert plan["harnessBinary"] == selected["harnessBinary"], (
        f"plan.json names {plan['harnessBinary']}, the entry selects "
        f"{selected['harnessBinary']}: run `python eval/lanes/fx3/refresh_plan.py`")
    assert harness_identity.matches(plan["harnessSha256"], selected["harnessSha256"]), (
        f"plan.json says {plan['harnessSha256']}, those bytes are {selected['harnessSha256']}")
    if harness_identity.configured() is not None:
        assert Path(plan["harnessBinary"]).resolve() != harness_identity.DEFAULT_BINARY.resolve(), (
            "the entry redirected the slot but the plan still names the slot: the plan must "
            "record the build that was selected, not the path that was asked for")


def test_the_generation_entry_says_the_plan_is_current():
    """The documented fix (`refresh_plan.py --check`) must be green on a clean tree."""
    completed = subprocess.run(
        [sys.executable, str(FX3 / "refresh_plan.py"), "--check"],
        cwd=str(FX3), capture_output=True, text=True, encoding="utf-8", timeout=300)

    assert completed.returncode == 0, (
        "the plan does not describe this tree; run `python eval/lanes/fx3/refresh_plan.py`\n"
        f"stdout={completed.stdout[-1200:]}\nstderr={completed.stderr[-800:]}")


def test_a_stale_plan_is_caught_by_the_generation_entry(tmp_path):
    """RED-proof for the gate itself: a moved digest must not pass `--check`."""
    planted = _read(PLAN)
    planted["harnessSha256"] = "sha256:" + "0" * 64
    plan_path = _write(tmp_path / "plan.json", planted)

    completed = subprocess.run(
        [sys.executable, str(FX3 / "refresh_plan.py"), "--check", "--plan", str(plan_path)],
        cwd=str(FX3), capture_output=True, text=True, encoding="utf-8", timeout=300)

    assert completed.returncode == 1, (completed.returncode, completed.stdout[-800:])
    report = json.loads(completed.stdout)
    assert report["upToDate"] is False
    assert "harnessSha256" in report["changed"], report["changed"]


# ------------------------------------------------- can a stale plan be graded anyway?
def test_a_stale_plan_digest_is_reported_and_never_becomes_the_identity(tmp_path):
    """The mismatch is a hint in the scoreboard; the stale value is never the identity."""
    planted = _read(PLAN)
    stale = "sha256:" + "0" * 64
    planted["harnessSha256"] = stale
    plan_path = _write(tmp_path / "plan.json", planted)
    evidence = tmp_path / "evidence"

    completed = _run_selftest(plan_path, evidence)
    assert completed.returncode == 0, (f"rc={completed.returncode}\n"
                                       f"stdout={completed.stdout[-1500:]}\n"
                                       f"stderr={completed.stderr[-1500:]}")
    scoreboard = _read(evidence / "scoreboard-gates.json")

    assert scoreboard["planHarnessSha256"] == stale, "the plan's claim is kept, labelled"
    assert scoreboard["harnessSha256"] != stale, (
        "the scoreboard quoted the plan's stale digest as this run's identity")
    assert scoreboard["harnessSha256"] == harness_identity.identity(
        planted["harnessBinary"])["harnessSha256"], (
        "the scoreboard must carry the digest of the bytes actually on disk")
    mismatch = scoreboard["harnessBinaryMismatch"]
    assert mismatch and mismatch["planSays"] == stale, (
        "a plan that disagrees with the binary on disk must say so in the scoreboard: "
        + json.dumps(scoreboard, ensure_ascii=False)[:900])
    assert mismatch["actual"] == scoreboard["harnessSha256"]
    assert scoreboard["planDrift"]["binary"]["ok"] is False
    assert "plan-drift" in completed.stdout, "the human-readable log must carry it too"


def test_a_plan_that_omits_a_sample_is_refused_before_anything_runs(tmp_path):
    """A plan that no longer enumerates the matrix would grade a subset silently."""
    planted = _read(PLAN)
    dropped = [row for row in planted["specs"] if not row.get("blocked")][0]["sample"]
    planted["specs"] = [row for row in planted["specs"] if row["sample"] != dropped]
    plan_path = _write(tmp_path / "plan.json", planted)
    evidence = tmp_path / "evidence"

    completed = _run_selftest(plan_path, evidence)

    assert completed.returncode == 3, (f"rc={completed.returncode}, expected the refusal "
                                        f"code 3\nstdout={completed.stdout[-1200:]}\n"
                                        f"stderr={completed.stderr[-1200:]}")
    assert dropped in completed.stderr, "the refusal names the sample the plan lost"
    assert not (evidence / "scoreboard-gates.json").exists(), (
        "a refused plan must not leave a scoreboard behind: a green from a smaller matrix "
        "is the thing this refusal exists to prevent")
