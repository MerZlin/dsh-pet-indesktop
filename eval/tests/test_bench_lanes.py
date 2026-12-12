"""The three bench lanes are files, and a file can be wrong in ways a run cannot.

A lane that says "pin 6ea5797" and a lane that says "pin main" look the same in a report and
behave differently a month later. These tests hold the properties that make a lane usable at
all: a revision that can be re-fetched, a scoring entry that exists upstream, a denominator
that adds up, a lock whose every line is a pin, and a claim about the score that does not
exceed what was run.

The harbour lane is asserted to be *blocked* on purpose. A blocked lane that quietly becomes
"ready" without a container runtime would be the first fabricated result in a set of files
whose whole point is that numbers are earned.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from eval import pool
from eval.tools import bench_ledger as ledger_module

LANES = pool.EVAL_ROOT / "lanes"
LANE_IDS = ("bfcl", "tau2", "harbor")

#: `requested-scope` and `observed` are the two honest labels for a local subset. Anything
#: that reads like a leaderboard claim is refused, because this tree cannot produce one.
ALLOWED_SCORE_KINDS = ("requested-scope", "observed", "non-official")


def load(lane: str) -> dict:
    return json.loads((LANES / lane / "bench.json").read_text(encoding="utf-8"))


def test_every_lane_declares_a_pin_a_frame_and_a_score_kind():
    for lane in LANE_IDS:
        manifest = load(lane)
        assert manifest["laneId"], lane
        assert manifest["status"] in ("ready", "blocked"), lane
        assert manifest["scoreKind"] in ALLOWED_SCORE_KINDS, (
            f"{lane}: scoreKind {manifest['scoreKind']!r} reads as a public leaderboard claim; "
            "a subset over a fixed denominator is not one")
        official = manifest["official"]
        assert re.fullmatch(r"[0-9a-f]{40}", official["commit"]), (
            f"{lane}: the commit pin must be a full sha so it can be re-fetched: "
            f"{official['commit']!r}")
        assert official["repository"].startswith("https://github.com/"), lane
        assert official["scoring"]["entries"], f"{lane}: no scoring entry named"
        assert manifest["c1"]["plannedCells"] > 0, lane
        assert manifest["c1"]["denominatorNote"].strip(), (
            f"{lane}: a plannedCells with no note is a label, not a frame")


def test_each_lane_says_why_it_does_not_reimplement_a_judge():
    """The one rule that makes these numbers mean anything: the judge is upstream's."""
    for lane in ("bfcl", "tau2"):
        scoring = load(lane)["official"]["scoring"]
        assert scoring.get("weDoNotImplement"), (
            f"{lane}: the lane must state that the check is official and not re-written here")


def test_the_bfcl_sample_is_frozen_and_the_arithmetic_holds():
    lane = load("bfcl")
    frozen = json.loads((LANES / "bfcl" / "resolved-ids.json").read_text(encoding="utf-8"))
    ids = [entry for category in frozen["categories"] for entry in category["entryIds"]]

    assert len(frozen["categories"]) == len(lane["c1"]["categories"]) == 6
    assert len(ids) == 18, "6 categories x 3 entries"
    assert len(set(ids)) == 18, "a duplicated id would score one entry twice"
    arithmetic = frozen["arithmetic"]
    assert arithmetic["cells"] == 6 * 3 * 2 == lane["c1"]["plannedCells"] == 36
    assert arithmetic["check"] == "6 x 3 x 2 = 36"

    for category in frozen["categories"]:
        assert len(category["entryIds"]) == 3, category["category"]
        assert re.fullmatch(r"[0-9a-f]{64}", category["dataSha256"]), category["category"]
        assert category["dataFile"].endswith(".json"), category["category"]


def test_the_bfcl_sample_excludes_the_categories_that_need_a_second_service():
    """A search backend that fails looks exactly like a model that cannot search."""
    excluded = load("bfcl")["c1"]["excludedCategories"]
    for category in ("web_search_base", "web_search_no_snippet"):
        assert category in excluded, (
            f"{category} needs a search API key; it cannot be in a C1 frame that is supposed "
            "to distinguish model behaviour from infrastructure")
    assert all("key" in reason or "stack" in reason or "data" in reason
               for reason in excluded.values()), excluded


def test_the_tau2_frame_matches_the_official_manifest_it_was_derived_from():
    official = load("tau2")["official"]
    data = official["data"]
    assert data["benchmarkVersion"] == "text-v1"
    assert data["revision"] == "regional-release-data-v16"
    assert data["cells"] == 18 and data["callsAtOneTrial"] == 900
    assert data["languages"] == ["en", "es", "hi", "ko", "pt", "zh"]
    assert data["domains"] == ["airline", "retail", "telecom"]
    for subset in data["taskSubsets"].values():
        assert re.fullmatch(r"[0-9a-f]{64}", subset["sha256"]), subset

    c1 = load("tau2")["c1"]
    assert c1["plannedCells"] == c1["arms"] * c1["trials"] * 1 == 2, (
        "1 task x 2 arms x 1 trial")
    assert c1["language"] == "zh", "this lane exists to exercise the Chinese cells"
    assert c1["plannedCells"] < data["callsAtOneTrial"], (
        "a subset must be visibly smaller than the official frame it borrows")


def test_the_harbor_lane_is_blocked_and_says_what_would_unblock_it():
    manifest = load("harbor")
    assert manifest["status"] == "blocked"
    kinds = {blocker["kind"] for blocker in manifest["blockers"]}
    assert {"container-runtime", "runtime-account"} <= kinds, kinds
    for blocker in manifest["blockers"]:
        assert blocker["detail"].strip() and blocker["evidence"].strip()
        assert blocker["unblock"].strip()
    assert manifest["c1"]["notExecutableHere"] is True, (
        "a blocked lane's C1 is a description, not a plan that could run by accident")


def test_the_recorded_source_conflict_is_reported_rather_than_resolved():
    """The research note cites a release that does not exist; v1.0 is what can be pinned."""
    conflict = [blocker for blocker in load("harbor")["blockers"]
                if blocker["kind"] == "source-conflict"]
    assert conflict, "the v1.1.0 / 30-task discrepancy must stay visible"
    detail = conflict[0]["detail"]
    assert "v1.1.0" in detail and "404" in detail and "v1.0" in detail


@pytest.mark.parametrize("lane", ("bfcl", "tau2"))
def test_every_lock_line_is_a_pin(lane):
    lock = LANES / lane / "lock" / "requirements.lock"
    lines = [line.strip() for line in lock.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.strip().startswith("#")]
    assert lines, f"{lane}: empty lock"
    for line in lines:
        assert re.match(r"^[A-Za-z0-9_.\-\[\]]+(==[^\s;]+)?( @ [^\s]+)?$", line), (
            f"{lane}: {line!r} is not a pin; a range in a lock is a resolution that will move")
    commit = load(lane)["official"]["commit"]
    assert commit in lock.read_text(encoding="utf-8"), (
        f"{lane}: the lock must name the source commit, or it pins a package nobody can fetch")


def test_the_locks_record_the_shims_they_needed():
    """Both lanes needed something the upstream pin set does not declare, on Python 3.13."""
    tau2_lock = (LANES / "tau2" / "lock" / "requirements.lock").read_text(encoding="utf-8")
    assert "audioop-lts==" in tau2_lock, (
        "Python 3.13 removed audioop; without the backport tau2 does not import")
    bfcl_lock = (LANES / "bfcl" / "lock" / "requirements.lock").read_text(encoding="utf-8")
    assert "numpy==1.26.4" in bfcl_lock, "the upstream pin must be recorded as it is"
    assert "soundfile==" in bfcl_lock, (
        "qwen-agent imports soundfile without depending on it; every bfcl subcommand dies "
        "without it")


def test_every_lane_plans_inside_the_hard_caps():
    """A lane is a subset of the budget, not a renegotiation of it."""
    for lane in LANE_IDS:
        manifest = load(lane)
        ledger = ledger_module.Ledger(manifest)
        for pool_name, amount in manifest["budgets"].items():
            assert amount <= ledger_module.HARD_CAPS[pool_name], (lane, pool_name)
            assert amount < ledger_module.HARD_CAPS[pool_name], (
                f"{lane}: {pool_name} plans to the whole hard cap, which reads as a target")


def test_no_lane_holds_a_credential():
    """The lanes travel in git; the key does not travel with them."""
    for lane in LANE_IDS:
        for path in (LANES / lane).rglob("*.json"):
            document = json.loads(path.read_text(encoding="utf-8"))
            assert ledger_module.find_secret(document) is None, (
                f"{path} carries a key-shaped field; keys live in the child environment "
                "only, via eval/tools/provider_env.py")
