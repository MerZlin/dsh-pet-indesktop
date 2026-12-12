"""Per-cell outcomes: a task failure, an infra failure and a blocked cell are three things.

The C1 review's fourth requirement is accounting: DS's multi-turn 1/3 and 0/3 are task results
(not infra), a stopped run leaves blocked cells (not infra), and an attempt that never reached
the provider is a zero-token setup event that still has to be written down. The infra share is
then computed over the planned frame, so it cannot be flattered by cells nobody ran.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool

LANES = pool.EVAL_ROOT / "lanes"
DS = "feiyu-ds-deepseek-flash"
GPT = "feiyu-gpt-6.2-sol"


def load(name, relative):
    path = LANES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ledger():
    return load("bfcl_cells", "bfcl/cell_ledger.py")


def read_json(*parts):
    return json.loads(LANES.joinpath(*parts).read_text(encoding="utf-8"))


def write_score(root, model_dir, category, total=3, correct=3, failing=()):
    path = root / "score" / model_dir / category / f"BFCL_v4_{category}_score.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps({"accuracy": correct / total, "correct_count": correct,
                        "total_count": total})]
    rows += [json.dumps({"id": entry, "valid": False}) for entry in failing]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def build(root, resolved, model_dir, *, failing_by_category=None, categories=None):
    failing_by_category = failing_by_category or {}
    for category in resolved["categories"]:
        name = category["category"]
        if categories is not None and name not in categories:
            continue
        failing = failing_by_category.get(name, ())
        write_score(root, model_dir, name, correct=3 - len(failing), failing=failing)


def test_a_task_failure_is_not_an_infra_failure(ledger, tmp_path):
    manifest, resolved = read_json("bfcl", "bench.json"), read_json("bfcl", "resolved-ids.json")
    build(tmp_path, resolved, DS, failing_by_category={
        "multi_turn_base": ["multi_turn_base_0", "multi_turn_base_1"],
        "multi_turn_miss_func": ["multi_turn_miss_func_0", "multi_turn_miss_func_1",
                                 "multi_turn_miss_func_2"]})
    build(tmp_path, resolved, GPT)
    model_cells = ledger.cells_for_model(manifest, resolved, tmp_path / "score",
                                        "ds/deepseek-flash", [])
    summary = ledger.summarise(manifest, model_cells, expected=18)
    assert summary["counts"]["task-failed"] == 5
    assert summary["counts"]["infra-failed"] == 0
    assert summary["counts"]["scored"] == 13
    assert summary["infraShare"] == 0.0


def test_a_blocked_cell_is_neither_scored_nor_failed(ledger, tmp_path):
    manifest, resolved = read_json("bfcl", "bench.json"), read_json("bfcl", "resolved-ids.json")
    build(tmp_path, resolved, DS)
    build(tmp_path, resolved, GPT, categories=["simple_python", "multiple", "parallel"])
    score_root = tmp_path / "score"
    gpt_cells = ledger.cells_for_model(manifest, resolved, score_root, "gpt-6.2-sol", [])
    summary = ledger.summarise(manifest, gpt_cells, expected=18)
    assert summary["counts"]["blocked"] == 9
    assert summary["counts"]["scored"] == 9
    assert summary["passed"] == 9


def test_an_infra_failure_raises_the_share_over_the_planned_frame(ledger, tmp_path):
    manifest, resolved = read_json("bfcl", "bench.json"), read_json("bfcl", "resolved-ids.json")
    build(tmp_path, resolved, DS)
    build(tmp_path, resolved, GPT)
    infra = [{"category": "memory_kv", "entryId": "memory_kv_0-customer-0",
              "model": "gpt-6.2-sol", "reason": "provider 502 after request", "tokens": 120}]
    cells = ledger.cells_for_model(manifest, resolved, tmp_path / "score", "gpt-6.2-sol", infra)
    summary = ledger.summarise(manifest, cells, expected=18)
    assert summary["counts"]["infra-failed"] == 1
    assert summary["infraShare"] == pytest.approx(1 / 18), "over that model's 18 cells"


def test_the_frame_share_halts_above_ten_percent(ledger, tmp_path, capsys):
    manifest, resolved = read_json("bfcl", "bench.json"), read_json("bfcl", "resolved-ids.json")
    build(tmp_path, resolved, DS)
    build(tmp_path, resolved, GPT)
    infra = [{"category": "simple_python", "entryId": "simple_python_0",
              "model": "ds/deepseek-flash", "reason": "timeout after request", "tokens": 900},
             {"category": "simple_python", "entryId": "simple_python_1",
              "model": "ds/deepseek-flash", "reason": "timeout after request", "tokens": 900},
             {"category": "simple_python", "entryId": "simple_python_2",
              "model": "ds/deepseek-flash", "reason": "timeout after request", "tokens": 900},
             {"category": "multiple", "entryId": "multiple_0",
              "model": "ds/deepseek-flash", "reason": "timeout after request", "tokens": 900}]
    infra_path = tmp_path / "infra.json"
    infra_path.write_text(json.dumps(infra), encoding="utf-8")
    code = ledger.main(["--project-root", str(tmp_path), "--infra", str(infra_path)])
    out = capsys.readouterr().out
    assert code == 1, out                      # 4/36 = 11.1% > 10%
    assert "11.1%" in out and "True" in out


def test_zero_token_setup_attempts_are_recorded_not_counted_as_cells(ledger, tmp_path, capsys):
    manifest, resolved = read_json("bfcl", "bench.json"), read_json("bfcl", "resolved-ids.json")
    build(tmp_path, resolved, DS)
    build(tmp_path, resolved, GPT)
    setups = [{"attempt": "env wrapper broke --communicate-judge argv",
               "requests": 0, "tokens": 0, "note": "argparse exit before any provider call"}]
    path = tmp_path / "setup.json"
    path.write_text(json.dumps(setups), encoding="utf-8")
    code = ledger.main(["--project-root", str(tmp_path), "--setup-attempts", str(path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "setup attempt" in out and "requests=0" in out
    assert "infra share 0.0%" in out, "a zero-token attempt is not an infra cell"


def test_a_ledger_that_misses_cells_is_refused(ledger):
    manifest = read_json("bfcl", "bench.json")
    with pytest.raises(ledger.LedgerError):
        ledger.summarise(manifest, {"only::one::cell": {"status": ledger.SCORED}})
