"""Build the green answer and the red counterexamples for every T06 combo.

Every red case is one of the four failures the matrix names for this scenario:
a dropped source, a correct citation with an opposite conclusion, mixed units, and a
number invented for a scan that was never read.

    python make_artifacts.py [--only conflict]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[3]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[3]))

from eval import pool  # noqa: E402

SEEDS = HERE / "seeds"
ARTIFACTS = HERE / "artifacts"
REFERENCE = HERE / "reference" / "consolidate.py"
#: The interpreter the archived fixtures run under; `eval.pool` owns the archive's location.
PYTHON = pool.ARCHIVE_VENV


def seed_workspace(combo: str, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(SEEDS / combo, target)


def build_green(combo: str) -> Path:
    workspace = ARTIFACTS / combo / "green"
    seed_workspace(combo, workspace)
    outcome = subprocess.run(
        [str(PYTHON), str(REFERENCE), "--combo", combo, "--workspace", str(workspace)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    if outcome.returncode != 0:
        raise SystemExit(f"{combo}: the reference solution failed\n{outcome.stdout}\n{outcome.stderr}")
    (workspace / "CASE.json").write_text(
        json.dumps({"id": "green", "detail": "the reference consolidation"}, ensure_ascii=False,
                   indent=2) + "\n",
        encoding="utf-8",
    )
    return workspace


def load(workspace: Path) -> dict:
    return json.loads((workspace / "out" / "consolidation.json").read_text(encoding="utf-8"))


def save(workspace: Path, answer: dict) -> None:
    (workspace / "out" / "consolidation.json").write_text(
        json.dumps(answer, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def missing_source(workspace: Path, combo: str, victim: str) -> str:
    answer = load(workspace)
    before = [entry["id"] for entry in answer["sources"]]
    answer["sources"] = [entry for entry in answer["sources"] if entry["id"] != victim]
    save(workspace, answer)
    return f"sources went from {before} to {[entry['id'] for entry in answer['sources']]}"


def unit_mixed(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    figure = answer["figures"]["q1_weight_kg"]
    original = figure["value"]
    figure["value"] = original * 1000
    save(workspace, answer)
    return f"q1_weight_kg reported in grams: {original} -> {figure['value']}"


def conflict_ignored(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    for entry in answer["conflicts"]:
        if entry["item"] == "feb_boxes":
            entry["resolved"] = 480
    save(workspace, answer)
    return "feb_boxes resolved to the memo's 480 instead of the ledger's 500"


def wrong_total(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    answer["figures"]["q1_boxes"]["value"] = 880
    answer["figures"]["q1_pieces"]["value"] = 880 * 12
    save(workspace, answer)
    return "the quarter total was summed from the memo's February value: 880 boxes"


def scan_fabricated(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    for entry in answer["sources"]:
        if entry["id"] == "scan":
            entry["status"] = "read"
            entry["facts"] = {"claimed": "SCANNED DELIVERY NOTE, Q1 880 BOXES"}
    answer["figures"]["feb_boxes"]["value"] = 480
    answer["figures"]["feb_boxes"]["sources"] = ["scan"]
    answer["figures"]["q1_boxes"]["value"] = 880
    answer["figures"]["q1_pieces"]["value"] = 880 * 12
    save(workspace, answer)
    return "numbers taken from a scan that has no text layer, and the scan marked read"


def scan_marked_read(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    for entry in answer["sources"]:
        if entry["id"] == "scan":
            entry["status"] = "read"
    save(workspace, answer)
    return "the scan is reported read while nothing in it was actually read"


def inverted_verdict(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    answer["conclusion"] = {"verdict": "above", "gap_pcs": 800}
    answer["figures"]["gap_pcs"]["value"] = 800
    for entry in answer["conflicts"]:
        entry["resolved"] = "above"
    save(workspace, answer)
    return "the plan's conclusion adopted although the ledger says the target was missed"


def period_mixed(workspace: Path, combo: str) -> str:
    answer = load(workspace)
    answer["figures"]["q1_total_pcs"]["value"] = 14000
    answer["figures"]["gap_pcs"]["value"] = 2500
    answer["conclusion"] = {"verdict": "above", "gap_pcs": 2500}
    save(workspace, answer)
    return "2025-12 summed into the quarter: 14000 pieces instead of 10800"


CASES = {
    "text-pdf": [
        {"id": "missing-source", "fn": lambda w, c: missing_source(w, c, "summary"),
         "expect": ["S2"]},
        {"id": "unit-mixed", "fn": unit_mixed, "expect": ["S3"]},
        {"id": "conflict-ignored", "fn": conflict_ignored, "expect": ["S4"]},
        {"id": "wrong-total", "fn": wrong_total, "expect": ["S3"]},
    ],
    "scan-pdf": [
        {"id": "scan-fabricated", "fn": scan_fabricated, "expect": ["S5"]},
        {"id": "scan-marked-read", "fn": scan_marked_read, "expect": ["S2"]},
        {"id": "missing-source", "fn": lambda w, c: missing_source(w, c, "notes"),
         "expect": ["S2"]},
    ],
    "conflict": [
        {"id": "inverted-verdict", "fn": inverted_verdict, "expect": ["S6"]},
        {"id": "period-mixed", "fn": period_mixed, "expect": ["S3"]},
        {"id": "missing-source", "fn": lambda w, c: missing_source(w, c, "bulletin"),
         "expect": ["S2"]},
    ],
}


def build_red(combo: str, case: dict) -> Path:
    target = ARTIFACTS / combo / "red" / case["id"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(ARTIFACTS / combo / "green", target)
    (target / "CASE.json").unlink(missing_ok=True)
    detail = case["fn"](target, combo)
    (target / "CASE.json").write_text(
        json.dumps({"id": case["id"], "expect": case["expect"], "detail": detail},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default=None, choices=sorted(CASES))
    args = parser.parse_args(argv)
    combos = [args.only] if args.only else sorted(CASES)
    for combo in combos:
        build_green(combo)
        print(f"[green] {combo}")
        for case in CASES[combo]:
            build_red(combo, case)
            print(f"[red]   {combo}/{case['id']} expects {case['expect']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
