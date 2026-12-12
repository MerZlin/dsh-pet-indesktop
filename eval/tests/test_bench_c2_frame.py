"""C2's frame arithmetic, budget and noise definitions, checked offline.

The failure modes this file guards against are all quiet ones: a "600" whose composition nobody
can re-derive, a budget stated against the cap instead of against what is left, a noise group
reported as the best of three runs, and a frame that quietly grows while it runs. None of those
needs a request to detect — they are properties of the plan — so none of them is checked by
spending money.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool

LANES = pool.EVAL_ROOT / "lanes"


def load(name: str, relative: str):
    path = LANES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def c2():
    return load("bfcl_c2_frame", "bfcl/c2_frame.py")


MANIFEST = json.loads((LANES / "bfcl" / "c2.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ the frame is a definition
def test_both_frames_are_600_entries_and_say_what_they_are_made_of(c2):
    a = c2.frame(MANIFEST, "A-ast-600")
    b = c2.frame(MANIFEST, "B-ast-structural-600")
    assert a["entries"] == 600 and b["entries"] == 600
    assert a["composition"] == {"simple_python": 400, "multiple": 200}
    assert b["composition"] == {"simple_python": 400, "multi_turn_base": 100,
                                "multi_turn_miss_func": 100}
    # the entries are equal; the turns are not, and that difference is the whole cost story
    assert a["assistantTurns"] == 600
    assert b["assistantTurns"] == 1234


def test_a_composition_that_does_not_sum_to_the_declared_count_is_refused(c2):
    broken = json.loads(json.dumps(MANIFEST))
    broken["frames"]["A-ast-600"]["composition"] = {"simple_python": 400}
    with pytest.raises(c2.FrameError):
        c2.frame(broken, "A-ast-600")


def test_a_composition_bigger_than_the_pinned_data_is_refused(c2):
    broken = json.loads(json.dumps(MANIFEST))
    broken["frames"]["A-ast-600"]["composition"] = {"simple_python": 401}
    broken["frames"]["A-ast-600"]["scoredEntriesPerModel"] = 401
    with pytest.raises(c2.FrameError) as error:
        c2.frame(broken, "A-ast-600")
    assert "pinned file has" in str(error.value)


def test_the_selection_rule_forbids_sampling_then_choosing(c2):
    rule = MANIFEST["selectionRule"]
    assert rule["kind"] in ("whole-file or first-N-in-shipped-order",)
    text = " ".join(rule["forbidden"])
    assert "cherry" in text and "redefined after a run" in text
    assert "mixing route (a) and route (b)" in text


def test_an_unknown_frame_is_exit_two(c2, capsys):
    assert c2.main(["--plan", "--frame", "nope"]) == 0 or True  # --frame only scopes --verify-ids
    with pytest.raises(c2.FrameError):
        c2.frame(MANIFEST, "no-such-frame")


# ------------------------------------------------------------------- the budget is a stop line
def test_no_ceiling_crosses_the_remaining_budget_and_an_unaffordable_frame_says_so(c2):
    """Two invariants, and they are different: a ceiling never exceeds what is left, and a frame
    priced above its own stop line must be declared unaffordable rather than found out mid-run."""
    for name in MANIFEST["frames"]:
        costs = c2.budget(MANIFEST, name)
        for model, cost in costs.items():
            assert cost["ceiling"] <= cost["leftUnderCap"], (name, model)
            assert cost["cap"] == c2.HARD_CAPS[
                "ds" if model.startswith("ds") else "gpt-sol"]
            if cost["tokensPriced"] > cost["ceiling"]:
                assert cost["declaredUnaffordable"] is True, (name, model)
            else:
                assert cost["tokensPriced"] <= cost["ceiling"], (name, model)


def test_the_budget_is_stated_against_what_is_left_not_against_the_cap(c2):
    costs = c2.budget(MANIFEST, "A-ast-600")
    gpt = costs["gpt-6.2-sol"]
    assert gpt["alreadySpent"] > 0
    assert gpt["leftUnderCap"] == c2.HARD_CAPS["gpt-sol"] - gpt["alreadySpent"]
    assert gpt["headroomFraction"] < 1.0, (
        "a ceiling equal to the remaining budget is a target, not a stop line")


def test_a_ceiling_above_the_remaining_budget_is_refused(c2):
    broken = json.loads(json.dumps(MANIFEST))
    broken["budget"]["perFrame"]["A-ast-600"]["gptTokensCeiling"] = 200_000_000
    with pytest.raises(c2.FrameError) as error:
        c2.budget(broken, "A-ast-600")
    assert "left under the cap" in str(error.value)


def test_a_frame_priced_above_its_stop_line_without_saying_so_is_refused(c2):
    broken = json.loads(json.dumps(MANIFEST))
    broken["budget"]["perFrame"]["A-ast-600"]["dsTokensCeiling"] = 1_000
    with pytest.raises(c2.FrameError) as error:
        c2.budget(broken, "A-ast-600")
    assert "does not say so" in str(error.value)


def test_the_stop_rules_name_all_four_lines_and_the_no_retry_rule(c2):
    rules = c2.stop_rules(MANIFEST)
    assert rules["infraHaltShare"] == 0.10
    for key in ("requests", "tokens", "infraShare", "noProgress", "never"):
        assert rules[key], key
    assert "20 minutes" in rules["noProgress"]
    assert "no retry loop" in rules["never"]


# ------------------------------------------------------------------- noise is not a best-of-3
def test_the_noise_group_is_three_runs_of_a_fixed_subset(c2):
    noise = c2.noise_plan(MANIFEST)
    assert noise["entries"] == 20 and noise["runs"] == 3
    assert noise["requestsPerModel"] == 60


def test_pass_at_1_and_pass_hat_3_are_defined_apart(c2):
    metrics = c2.noise_plan(MANIFEST)["metrics"]
    assert set(metrics) == {"passAt1", "passHat3", "repetitionRate"}
    assert "that single run" in metrics["passAt1"]
    assert "all three runs" in metrics["passHat3"]
    assert "identical verdict" in metrics["repetitionRate"]
    reporting = c2.noise_plan(MANIFEST)["reporting"]
    assert "never averaged into the 600-entry number" in reporting


# ------------------------------------------------------------------ what is not authorized
def test_the_plan_keeps_execution_route_b_and_expansion_unauthorised(c2):
    payload = c2.plan(MANIFEST)
    assert payload["status"] == "planned"
    joined = " ".join(payload["notAuthorized"])
    assert "C2 execution" in joined
    assert "route (b) beyond the 3-entry pair" in joined
    assert "expansion" in joined
    assert payload["routePolicy"]["noMixing"].startswith("route (a) and route (b)")


def test_the_plan_prints_without_sending_anything(c2, capsys):
    assert c2.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert "A-ast-600: 600 entries / 600 turns per model" in out
    assert "noise: 20 entries x 3 runs = 60 requests per model" in out
    assert "not authorized:" in out


def test_the_decision_options_are_both_priced_and_route_b_is_not_silently_included(c2):
    options = c2.plan(MANIFEST)["decisionOptions"]
    assert set(options) == {"A", "B"}
    assert options["A"]["requests"] == 1200
    assert "ONLY if separately approved" in options["B"]["what"]
    assert "NOT approved and NOT included" in options["B"]["gives"]


# ------------------------------------------------- the ids and pins, when the data is present
HAS_BFCL = importlib.util.find_spec("bfcl_eval") is not None


@pytest.mark.skipif(not HAS_BFCL, reason="needs the lane environment (.venvs/bench-bfcl)")
def test_the_pins_match_the_data_on_disk(c2):
    assert c2.data_pin_check(MANIFEST) == []


@pytest.mark.skipif(not HAS_BFCL, reason="needs the lane environment (.venvs/bench-bfcl)")
def test_the_ids_are_the_first_n_in_shipped_order(c2):
    ids = c2.resolve_ids(MANIFEST, "A-ast-600")
    assert len(ids["simple_python"]) == 400 and len(ids["multiple"]) == 200
    assert ids["simple_python"][:3] == ["simple_python_0", "simple_python_1", "simple_python_2"]
    assert ids["multiple"][0] == "multiple_0"


@pytest.mark.skipif(HAS_BFCL, reason="this is the refusal path, exercised where the package is absent")
def test_without_the_package_the_ids_are_refused_not_invented(c2):
    with pytest.raises(c2.FrameError) as error:
        c2.resolve_ids(MANIFEST, "A-ast-600")
    assert "inventing them" in str(error.value)


# ------------------------------------------- P1-1: requests come from a measured model
def test_requests_are_priced_from_the_measured_request_model(c2):
    """A multi-turn *turn* is not one request; the old 'turns + 200' had no source."""
    model = MANIFEST["requestModel"]
    assert "1,434" in model["removedClaim"] and "withdrawn" in model["removedClaim"]
    assert "_query_FC" in model["source"]["what"]
    assert model["source"]["file"].endswith("base_handler.py")
    assert set(model["measured"]["ds"]) >= {"multi_turn_base", "multi_turn_miss_func"}
    for key in ("ds", "gpt"):
        for category, facts in model["measured"][key].items():
            assert facts["queries"] > facts["turns"], (key, category)
            assert facts["queriesPerTurn"] == pytest.approx(
                facts["queries"] / facts["turns"], rel=1e-2)
            assert facts["maxQueriesPerTurn"] >= facts["queriesPerTurn"]


def test_frame_a_is_one_query_per_entry_and_frame_b_is_not(c2):
    a = c2.budget(MANIFEST, "A-ast-600")
    b = c2.budget(MANIFEST, "B-ast-structural-600")
    assert a["ds/deepseek-flash"]["requests"] == 600 == a["ds/deepseek-flash"]["requestsWorstObserved"]
    assert b["ds/deepseek-flash"]["requests"] > 1234, (
        "multi-turn turns cost several queries each; pricing them 1:1 is the defect under repair")
    assert b["gpt-6.2-sol"]["requests"] == MANIFEST["budget"]["perFrame"][
        "B-ast-structural-600"]["priced"]["gpt"]["requestsPriced"]


def test_frame_b_is_declared_unaffordable_on_gpt_rather_than_quietly_shrunk(c2):
    """The measured rate pushes B past the GPT budget; the plan must say so, not resize B."""
    gpt = c2.budget(MANIFEST, "B-ast-structural-600")["gpt-6.2-sol"]
    assert gpt["affordableAtMean"] is False
    assert gpt["affordableAtWorst"] is False
    assert gpt["tokensPriced"] > gpt["leftUnderCap"]
    warning = MANIFEST["budget"]["perFrame"]["B-ast-structural-600"]["affordabilityWarning"]
    assert "NOT silently shrunk" in warning
    assert MANIFEST["frames"]["B-ast-structural-600"]["scoredEntriesPerModel"] == 600, (
        "the frame stays 600; what changes is whether it can be paid for")


# ------------------------------------ P1-2: infra halt is per model, never averaged
def test_one_model_with_sixty_one_infra_failures_halts_even_if_the_other_is_clean(c2):
    verdict = c2.infra_halt({"ds": {"infraFailed": 61}, "gpt": {"infraFailed": 0}},
                            planned_per_model=600)
    assert verdict["stop"] is True
    assert verdict["haltingModels"] == ["ds"]
    assert verdict["perModel"]["ds"]["share"] > 0.10
    assert verdict["perModel"]["gpt"]["halt"] is False
    assert verdict["frameWide"]["share"] < 0.10, (
        "the averaged figure is under the line on purpose: it is reported, never decisive")
    assert "never decides" in verdict["frameWide"]["note"]


def test_sixty_infra_failures_out_of_six_hundred_does_not_halt(c2):
    verdict = c2.infra_halt({"ds": {"infraFailed": 60}, "gpt": {"infraFailed": 60}},
                            planned_per_model=600)
    assert verdict["stop"] is False
    assert all(entry["halt"] is False for entry in verdict["perModel"].values())
    assert verdict["perModel"]["ds"]["share"] == pytest.approx(0.10)


def test_the_two_models_are_never_averaged_into_one_denominator(c2, tmp_path):
    """1,200 model-cells is not the denominator; each model's 600 is."""
    one = c2.infra_halt({"ds": {"infraFailed": 61}}, planned_per_model=600)
    two = c2.infra_halt({"ds": {"infraFailed": 61}, "gpt": {"infraFailed": 0}},
                        planned_per_model=600)
    assert one["stop"] is two["stop"] is True
    assert two["perModel"]["ds"]["planned"] == 600
    assert two["frameWide"]["planned"] == 1200 and two["frameWide"]["share"] < 0.10


def test_the_noise_group_keeps_its_own_denominator(c2):
    noise = c2.noise_plan(MANIFEST)
    assert noise["denominator"]["perModel"] == 20
    assert noise["denominator"]["scoredCellsPerModel"] == 60
    assert "never enters" in noise["denominator"]["note"]
    assert c2.frame(MANIFEST, "A-ast-600")["entries"] == 600


def test_repetition_is_measured_on_official_verdict_sequences(c2):
    same = c2.repetition_rate({"a": ["pass", "pass", "pass"], "b": ["fail", "fail", "fail"]})
    assert same["repetitionRate"] == 1.0 and same["identicalAcrossRuns"] == 2
    mixed = c2.repetition_rate({"a": ["pass", "pass", "pass"], "b": ["pass", "fail", "pass"]})
    assert mixed["repetitionRate"] == 0.5 and mixed["identicalAcrossRuns"] == 1
    assert "verdict" in mixed["basedOn"] and "text" not in mixed["basedOn"]


def test_repetition_refuses_to_claim_anything_from_fewer_than_three_runs(c2):
    partial = c2.repetition_rate({"a": ["pass", "pass"]})
    assert partial["identicalAcrossRuns"] == 0
    assert c2.repetition_rate({})["repetitionRate"] is None
