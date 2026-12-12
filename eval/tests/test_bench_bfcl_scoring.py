"""The BFCL score gate: per model, and fail-closed.

Two rounds of review shaped this file, both times because a real run exposed something a
plausible-looking check would have missed:

* BFCL writes a score row only for an entry that did **not** pass, so a perfect category is a
  header and no rows. A gate that demands every declared id as a row fails a perfect run.
* The score tree holds one directory per model. A gate that keys on the filename alone lets two
  half-finished models add up to "six categories, 18 scored" and go green — which is exactly the
  false green the C1 review named.

So the tests below pin three things: the mechanical contract read from official artefacts, the
per-model partition (including the current real shape: DS complete, GPT half), and the explicit
partial mode that cannot be quoted as the two-model gate.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool

LANES = pool.EVAL_ROOT / "lanes"

#: The registry directory names the real runs write under.
DS = "feiyu-ds-deepseek-flash"
GPT = "feiyu-gpt-6.2-sol"


def load_module(name: str, relative: str):
    path = LANES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bfcl():
    return load_module("bfcl_run_c1_scoring", "bfcl/run_c1.py")


def read_json(*parts):
    return json.loads(LANES.joinpath(*parts).read_text(encoding="utf-8"))


def write_score(root, model_dir, category, *, total=3, correct=None, extra_rows=()):
    """One official score file: header row first, then a row per *failing* entry."""
    path = root / "score" / model_dir / category / f"BFCL_v4_{category}_score.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    correct = total if correct is None else correct
    header = {"accuracy": correct / total if total else 0.0,
              "correct_count": correct, "total_count": total}
    rows = [json.dumps(header)] + [json.dumps({"id": row, "valid": False})
                                   for row in extra_rows]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def build_model(root, resolved, model_dir, categories=None, **kwargs):
    wanted = categories or [c["category"] for c in resolved["categories"]]
    for category in resolved["categories"]:
        if category["category"] in wanted:
            write_score(root, model_dir, category["category"], **kwargs)
    return root


# ----------------------------------------------------------------- the declared contract
def test_the_contract_is_18_scored_and_10_billed_prerequisites(bfcl):
    resolved = read_json("bfcl", "resolved-ids.json")
    contract = bfcl.scoring_contract(resolved)
    assert contract["scoredTotal"] == 18
    assert contract["prerequisiteTotal"] == 10
    assert len(contract["scoredIdsPerCategory"]) == 6
    for ids in contract["scoredIdsPerCategory"].values():
        assert len(ids) == 3
    assert all("memory_kv" in entry for entry in contract["prerequisiteIds"])
    assert not set(contract["prerequisiteIds"]) & {
        entry for ids in contract["scoredIdsPerCategory"].values() for entry in ids}


def test_the_contract_forbids_a_prerequisite_score_file(bfcl):
    contract = bfcl.scoring_contract(read_json("bfcl", "resolved-ids.json"))
    assert contract["forbiddenScoreFiles"] == ["BFCL_v4_memory_kv_prereq_score.json"]


def test_the_mechanism_is_cited_by_code_location(bfcl):
    mechanism = bfcl.SCORING_MECHANISM
    assert "include_prereq=False" in mechanism["promptLoader"]
    assert "is_memory_prereq" in mechanism["prereqSkip"]
    assert "extract_test_category_from_id" in mechanism["writeGrouping"]
    assert "total_count = len(model_result)" in mechanism["denominator"]
    assert "13 != 3" in mechanism["consequence"]
    assert "0 model requests" in mechanism["provenBy"]


# ---------------------------------------------------------------- the per-model partition
def test_two_complete_models_are_the_only_shape_that_goes_green(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert ok, detail["problems"]
    assert detail["gateKind"] == "two-model-complete"
    assert detail["observedScoredTotal"] == 36
    assert all(entry["ok"] for entry in detail["perModel"].values())
    assert all(entry["scoredTotal"] == 18 for entry in detail["perModel"].values())


def test_the_current_real_shape_fails_and_names_the_gpt_gap(bfcl, tmp_path):
    """DS complete + GPT half is the state the real C1 tree is in; it must not be green."""
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT,
                categories=["simple_python", "multiple", "parallel"])
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert detail["observedScoredTotal"] == 27, "18 + 9, reported as what it is"
    ds = detail["perModel"]["ds/deepseek-flash"]
    gpt = detail["perModel"]["gpt-6.2-sol"]
    assert ds["ok"] is True and ds["scoredTotal"] == 18
    assert gpt["ok"] is False and gpt["scoredTotal"] == 9
    assert gpt["missing"] == ["multi_turn_base", "multi_turn_miss_func", "memory_kv"]
    assert any("gpt-6.2-sol" in problem and "memory_kv" in problem
               for problem in detail["problems"])


def test_one_partial_model_cannot_be_rescued_by_the_other(bfcl, tmp_path):
    """The mirror image: GPT complete, DS half. Same verdict, different model named."""
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, GPT)
    build_model(tmp_path, resolved, DS, categories=["simple_python", "multiple", "parallel"])
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert detail["perModel"]["gpt-6.2-sol"]["ok"] is True
    assert detail["perModel"]["ds/deepseek-flash"]["missing"] == [
        "multi_turn_base", "multi_turn_miss_func", "memory_kv"]


def test_the_partial_mode_is_named_and_only_covers_one_model(bfcl, tmp_path):
    """A single-model check is allowed, but it must announce itself as narrower."""
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT, categories=["simple_python"])
    ok, detail = bfcl.verify_scoring(tmp_path, partial_model="ds/deepseek-flash")
    assert ok, detail["problems"]
    assert detail["gateKind"] == "partial-single-model"
    assert list(detail["perModel"]) == ["ds/deepseek-flash"]
    assert detail["observedScoredTotal"] == 18

    full_ok, _ = bfcl.verify_scoring(tmp_path)
    assert not full_ok, "the same tree must fail the two-model gate"


def test_an_undeclared_score_directory_is_reported(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    write_score(tmp_path, "some-other-model", "simple_python")
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert any("undeclared model" in problem for problem in detail["problems"])


# ------------------------------------------------------- the official artefact's own shape
def test_a_perfect_category_is_a_header_and_no_rows(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS, correct=3)   # 3/3: header only
    build_model(tmp_path, resolved, GPT, correct=3)
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert ok, detail["problems"]
    for entry in detail["perModel"].values():
        assert entry["scoredTotal"] == 18


def test_a_failing_row_outside_the_frozen_list_is_rejected(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    write_score(tmp_path, GPT, "simple_python", total=3, correct=2,
                extra_rows=["simple_python_999"])
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert any("outside the frozen list" in problem for problem in detail["problems"])


def test_a_score_that_counts_prerequisite_rows_is_rejected(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    memory = [c for c in resolved["categories"] if c["category"] == "memory_kv"][0]
    write_score(tmp_path, DS, "memory_kv", total=13, correct=0,
                extra_rows=list(memory["prerequisiteIds"]))
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert any("total_count 13" in problem for problem in detail["problems"])
    assert detail["perModel"]["ds/deepseek-flash"]["scoredTotal"] == 28, (
        "the gate reports what the official files say; it does not filter them down to 18")


def test_a_prerequisite_score_file_is_rejected_per_model(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    write_score(tmp_path, GPT, "memory_kv_prereq", total=10, correct=0,
                extra_rows=["memory_kv_prereq_0-customer-0"])
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert detail["prerequisiteScoreFiles"]
    assert any("prerequisite rows" in problem for problem in detail["problems"])


def test_a_missing_category_is_a_shortfall_not_a_smaller_frame(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    build_model(tmp_path, resolved, DS)
    build_model(tmp_path, resolved, GPT)
    (tmp_path / "score" / GPT / "multiple" / "BFCL_v4_multiple_score.json").unlink()
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert detail["perModel"]["gpt-6.2-sol"]["scoredTotal"] == 15
    assert "multiple" in detail["perModel"]["gpt-6.2-sol"]["missing"]


def test_no_score_tree_is_a_refusal_with_a_reason(bfcl, tmp_path):
    ok, detail = bfcl.verify_scoring(tmp_path)
    assert not ok
    assert any("run `bfcl evaluate` first" not in problem for problem in detail["problems"])
    assert all(not entry["ok"] for entry in detail["perModel"].values())


# ------------------------------------------------------------------- the lane's own files
def test_the_layout_requires_the_official_grouping_function(bfcl, capsys):
    code = bfcl.main(["--layout"])
    captured = capsys.readouterr()
    if code == 0:
        layout = json.loads(captured.out)
        assert len(layout) == 7 and sum(len(rows) for rows in layout.values()) == 28
    else:
        assert code == 2 and "not importable" in captured.err


def test_the_scoring_contract_is_readable_without_bfcl(bfcl, capsys):
    assert bfcl.main(["--scoring-contract"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scoredTotal"] == 18 and payload["prerequisiteTotal"] == 10


def test_the_registry_mapping_is_declared_once_and_agrees(bfcl):
    """The driver and the gate must agree on which directory belongs to which model."""
    manifest = read_json("bfcl", "bench.json")
    execute = load_module("bfcl_execute_registry", "bfcl/execute_c1.py")
    registry = manifest["c1"]["modelRegistry"]
    assert registry == execute.REGISTRY, (
        "c1.modelRegistry and execute_c1.REGISTRY disagree; one of them would write scores "
        "where the other does not look")


# ------------------------------------------- the official evaluator, when it is available
HAS_BFCL = importlib.util.find_spec("bfcl_eval") is not None


@pytest.mark.skipif(not HAS_BFCL, reason="needs the lane environment (.venvs/bench-bfcl)")
def test_the_official_evaluator_scores_three_rows_and_never_the_prerequisites(tmp_path):
    import os

    from bfcl_eval.eval_checker.eval_runner import main as evaluate_main

    model = "gorilla-openfunctions-v2"
    memory = tmp_path / "result" / model / "agentic" / "memory" / "kv"
    memory.mkdir(parents=True)
    scored = [f"memory_kv_{i}-customer-{i}" for i in range(3)]
    prereq = [f"memory_kv_prereq_{i}-customer-{i}" for i in range(10)]
    for name, ids in (("BFCL_v4_memory_kv_result.json", scored),
                      ("BFCL_v4_memory_kv_prereq_result.json", prereq)):
        (memory / name).write_text("\n".join(
            json.dumps({"id": entry, "result": [], "input_token_count": 100,
                        "output_token_count": 5, "latency": 0.1}) for entry in ids) + "\n",
            encoding="utf-8")
    previous = os.environ.get("BFCL_PROJECT_ROOT")
    os.environ["BFCL_PROJECT_ROOT"] = str(tmp_path)
    try:
        evaluate_main([model], ["memory_kv"], str(tmp_path / "result"),
                      str(tmp_path / "score"), partial_eval=True)
    finally:
        if previous is None:
            os.environ.pop("BFCL_PROJECT_ROOT", None)
        else:
            os.environ["BFCL_PROJECT_ROOT"] = previous

    score_file = tmp_path / "score" / model / "agentic" / "memory" / "kv" / \
        "BFCL_v4_memory_kv_score.json"
    rows = [json.loads(line) for line in score_file.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert rows[0]["total_count"] == 3
    assert {row["id"] for row in rows[1:]} <= set(scored)
    assert not list((tmp_path / "score").rglob("*_prereq_score.json"))
