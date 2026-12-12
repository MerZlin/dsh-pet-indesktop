"""`eval validate` has to fail, loudly, on the three things it exists to catch.

A validator that has only ever been run against a clean tree is a validator nobody has
tested. Each test below hands `validate` a deliberately broken suite in a temporary
directory (`PET_EVAL_SUITES`) and asserts the exit code, not the wording.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval import core, pool, runner, spec as spec_module, verify

REPO = pool.REPO_ROOT


def _run_validate(manifest: Path, suites: Path | None = None) -> subprocess.CompletedProcess:
    env = {"PET_EVAL_SUITES": str(suites)} if suites else {}
    import os

    merged = {**os.environ, **env, "PYTHONPATH": str(REPO)}
    return subprocess.run(
        [sys.executable, "-m", "eval.cli", "validate", "--manifest", str(manifest)],
        cwd=str(REPO), env=merged, capture_output=True, text=True, encoding="utf-8",
    )


def _copy_suite(tmp: Path, suite_id: str, spec_paths) -> Path:
    """A one-suite manifest in `tmp`, with a copy of each spec under test."""
    suites = tmp / "suites"
    suites.mkdir(parents=True, exist_ok=True)
    suite = core.read_json(pool.EVAL_ROOT / "suites" / f"{suite_id}.json")
    suite.pop("steps", None)
    suite.pop("adapter", None)
    suite.pop("blocked", None)
    tests_dir = tmp / "specs"
    tests_dir.mkdir(parents=True, exist_ok=True)
    for path in spec_paths:
        raw = core.read_json(path)
        (tests_dir / Path(path).name).write_text(
            json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    suite["specGlobs"] = [str(tests_dir / "*.json")]
    suite.pop("expected", None)
    (suites / f"{suite_id}.json").write_text(
        json.dumps(suite, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    manifest = tmp / "manifest.json"
    manifest.write_text(json.dumps({"manifestId": "tmp", "suites": [suite_id]},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def test_clean_suite_validates():
    completed = _run_validate(pool.EVAL_ROOT / "suites" / "release45.json")
    assert completed.returncode == 0, completed.stdout[-2000:]
    payload = json.loads(completed.stdout)
    assert payload["ok"] is True
    assert payload["staleCount"] == 0


def test_drifted_pin_fails_validation(tmp_path):
    specs = runner.suite_specs(runner.load_suite("gate-fx2"))
    manifest = _copy_suite(tmp_path, "gate-fx2", specs)
    target = tmp_path / "specs" / specs[0].name
    raw = core.read_json(target)
    raw["fixture"]["fingerprint"] = "sha256:" + "0" * 64
    target.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    completed = _run_validate(manifest, tmp_path / "suites")
    assert completed.returncode == 1, (
        f"a stale pin must not exit 0 (rc={completed.returncode}, "
        f"stdout={completed.stdout[-800:]!r}, stderr={completed.stderr[-1200:]!r})"
    )
    payload = json.loads(completed.stdout)
    assert payload["staleCount"] >= 1
    assert any("stale pin" in problem for problem in payload["problems"])


def test_empty_manifest_is_not_a_green_gate(tmp_path):
    manifest = tmp_path / "empty.json"
    manifest.write_text(json.dumps({"manifestId": "empty", "suites": []}) + "\n",
                        encoding="utf-8")
    completed = _run_validate(manifest)
    assert completed.returncode != 0
    assert "nothing would be judged" in completed.stdout


def test_unknown_suite_is_not_a_wildcard(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"manifestId": "m", "suites": ["no-such-suite"]}) + "\n",
                        encoding="utf-8")
    completed = _run_validate(manifest)
    assert completed.returncode != 0
    assert "unknown suite" in completed.stdout


def test_unversioned_pin_is_refused():
    """A digest with no algorithm named cannot be verified, so it is not a pin."""
    with pytest.raises(core.SpecError):
        core.pin_record("sha256:" + "0" * 64, None)
    with pytest.raises(core.SpecError):
        core.pin_record("absent", "eval-tree-1")


def test_unknown_digest_version_is_refused():
    with pytest.raises(core.UnknownDigestVersion):
        core.tree_digest(pool.EVAL_ROOT, version="eval-tree-0000")


def test_every_suite_spec_reads_through_the_one_model():
    """Every migrated spec, in every dialect, normalises into `EvalSpec`."""
    seen = set()
    for suite_id in core.read_json(pool.EVAL_ROOT / "suites" / "release45.json")["suites"]:
        suite = runner.load_suite(suite_id)
        blocked = {Path(item["spec"]).name for item in suite.get("blocked") or []}
        for path in runner.suite_specs(suite):
            if Path(path).name in blocked:
                continue
            loaded = spec_module.load(path)
            assert loaded.cell_id.count("/") == 1
            assert loaded.surface_kind, f"{path}: no execution surface"
            seen.add(loaded.dialect)
    assert seen, "no specs were read at all"
    assert seen <= set(spec_module.DIALECTS)


def test_denominator_never_drops_unjudged_cells():
    cells = [{"cellId": f"c{i}", "status": status}
             for i, status in enumerate(["pass", "fail", "stale", "skipped", "infraInvalid"])]
    summary = verify.summarize(cells, planned=10)
    assert summary["planned"] == 10
    assert summary["passed"] == 1
    assert summary["successRate"] == pytest.approx(0.1)
    assert summary["unexecuted"] == 5 + 5 - 5  # 5 missing from the run, none unseen
    assert verify.exit_code(summary) == 1


def test_a_run_of_only_passes_still_fails_if_it_is_short():
    cells = [{"cellId": "c1", "status": "pass"}]
    summary = verify.summarize(cells, planned=3)
    assert summary["passed"] == 1
    assert verify.exit_code(summary) == 1, "two of three samples missing is not a pass"


def test_unknown_status_is_never_a_pass():
    assert verify.normalize_status("something-new") == verify.FAIL
    assert verify.normalize_status(None) == verify.UNEXECUTED
    summary = verify.summarize([{"cellId": "c", "status": "something-new"}], planned=1)
    assert summary["passed"] == 0
    assert verify.exit_code(summary) == 1
