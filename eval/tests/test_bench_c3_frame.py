"""C3's frame, budget, certification and metrics — checked offline.

Every property here is one C1 left uncertain: the judge's usage was never observed, a rescore
reused cached verdicts, and "pass@1" could quietly become "best of three". So the tests are
written as refusals and as counterexamples rather than as happy paths:

* a cell whose judge was not observed is **uncertified** even though its reward exists;
* a task passing one of three trials must **not** appear in `pass^3`;
* 2 infra failures out of 12 cells per model **halts that model**; 1 does not; and the other
  model's health never offsets either.

No request is sent by any of it.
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
def c3():
    return load("tau2_c3_frame", "tau2/c3_frame.py")


MANIFEST = json.loads((LANES / "tau2" / "c3.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------------- the frame is the frame
def test_the_frame_is_four_tasks_three_trials_two_models(c3):
    cells = c3.cells(MANIFEST)
    assert len(cells) == 24
    assert len({cell["cellId"] for cell in cells}) == 24
    assert {cell["domain"] for cell in cells} == {"airline", "retail"}
    assert {cell["model"] for cell in cells} == {"ds/deepseek-flash", "gpt-6.2-sol"}
    assert {cell["trial"] for cell in cells} == {1, 2, 3}


def test_the_declared_tasks_are_fixed_in_pack_order(c3):
    """airline 3 and 7 are the first two tasks whose communicate_info is non-empty; retail 6 and
    8 are the pack's first two. Neither is a choice made after seeing a score."""
    tasks = MANIFEST["frame"]["tasks"]
    assert [t["packId"] for t in tasks["airline"]] == ["3_zh_identity", "7_zh_identity"]
    assert [t["packId"] for t in tasks["retail"]] == ["6_zh_identity", "8_zh_identity"]
    rule = MANIFEST["frame"]["selectionRule"]
    assert "communicate_info is non-empty" in rule
    assert "blocked" in rule and "NL-assertion judge model is hardcoded" in rule


def test_the_denominator_is_declared_before_the_run_and_matches_the_expansion(c3):
    denominator = c3.denominator(MANIFEST)
    assert denominator == {"perModel": 12, "bothModels": 24, "tasksPerModel": 4, "trials": 3}


def test_a_denominator_that_disagrees_with_the_expansion_is_refused(c3):
    broken = json.loads(json.dumps(MANIFEST))
    broken["frame"]["denominator"]["perModelCells"] = 10
    with pytest.raises(c3.FrameError):
        c3.denominator(broken)


def test_the_agent_is_the_official_one_and_not_the_harness(c3):
    official = c3.plan(MANIFEST)["official"]
    assert official["benchmark"] == "tau2-bench"
    assert official["commit"] == "989d3285ae669e49503324bdb9981bf14fccedeb"
    assert official["dataRevision"] == "regional-release-data-v16"
    assert "NOT the Feiyu Harness" in official["agentIsOfficial"]
    assert any("Harness claims" in item for item in c3.plan(MANIFEST)["notAuthorized"])


# --------------------------------------------------------------- certification is per role
def test_a_cell_without_an_observed_judge_is_uncertified(c3):
    """C1's exact shape: agent and simulator captured, the evaluation-phase judge missing."""
    verdict = c3.certification({
        "airline::0_zh_identity::gpt-6.2-sol::t1": {"agent": 5, "simulator": 4, "judge": 0},
        "airline::1_zh_identity::gpt-6.2-sol::t1": {"agent": 5, "simulator": 4, "judge": 1},
    })
    assert verdict["certified"] == 1
    assert verdict["uncertified"] == ["airline::0_zh_identity::gpt-6.2-sol::t1"]
    assert verdict["perCell"]["airline::0_zh_identity::gpt-6.2-sol::t1"]["missing"] == ["judge"]
    assert "never counted" in verdict["rule"] or "not its cost" in verdict["rule"]


def test_a_cell_missing_the_simulator_is_uncertified_too(c3):
    verdict = c3.certification({"c": {"agent": 3, "simulator": 0, "judge": 1}})
    assert verdict["perCell"]["c"]["missing"] == ["simulator"]


def test_the_capture_requirement_names_both_phases_and_the_judge_phase(c3):
    """The judge runs in the task phase for these tasks; the eval tap is a fallback only.

    The first C3 plan said the opposite and the real run disproved it, so the requirement is
    asserted with the corrected wording rather than the old claim.
    """
    capture = MANIFEST["usageCapture"]
    assert "llm_debug" in capture["taskPhase"]
    assert "communicate_info_eval" in capture["taskPhase"], (
        "the judge's official call tag belongs in the task-phase description")
    assert "fallback" in capture["evalPhase"].lower()
    assert "CustomLogger" in capture["evalPhase"]
    assert "bound to the cell's task and trial" in capture["certificationRule"]
    assert "c3_audit.certify" in capture["certificationRule"]
    assert "setup event" in capture["setupFailures"]
    assert MANIFEST["roles"]["judge"]["phase"].startswith("task")


# ------------------------------------------------------------------ pass@1 vs pass^3, apart
def test_pass_at_1_and_pass_hat_3_are_not_the_same_number(c3):
    metrics = c3.trials_metrics({"airline::0": [1.0, 0.0, 1.0], "retail::6": [1.0, 1.0, 1.0]})
    assert metrics["passHat3"] == 0.5, "one task passed all three, one did not"
    assert metrics["passAt1ByRun"] == {"trial1": 1.0, "trial2": 0.5, "trial3": 1.0}
    assert metrics["passAt1Mean"] == pytest.approx(2.5 / 3, rel=1e-3)
    assert "no best-of-three" in metrics["never"]


def test_a_task_that_passes_once_is_not_counted_as_a_pass_hat_3(c3):
    metrics = c3.trials_metrics({"t": [0.0, 1.0, 0.0]})
    assert metrics["passHat3"] == 0.0
    assert metrics["passAt1Mean"] == pytest.approx(1 / 3, rel=1e-3)


def test_a_task_with_the_wrong_trial_count_is_refused(c3):
    with pytest.raises(c3.FrameError):
        c3.trials_metrics({"t": [1.0, 0.0]})


def test_the_metrics_never_mix_with_the_bfcl_table(c3):
    assert "BFCL" in MANIFEST["metrics"]["never"]
    assert any("mixing τ² results with BFCL" in item or "mixing" in item
               for item in MANIFEST["notAuthorized"])


# -------------------------------------------------------------------- budget and halt lines
def test_ceilings_sit_under_the_remaining_cap_and_above_the_estimate(c3):
    for pool, cost in c3.pool_budget(MANIFEST).items():
        assert cost["cap"] == c3.HARD_CAPS[pool]
        assert cost["tokensEstimated"] <= cost["tokensCeiling"] <= cost["leftUnderCap"]


def test_c1_spend_is_subtracted_rather_than_re_counted(c3):
    budget = MANIFEST["budget"]
    assert budget["alreadySpent"]["ds"] > 0 and budget["alreadySpent"]["gpt-sol"] > 0
    assert "not re-counted" in budget["alreadySpent"]["note"]
    plan = c3.pool_budget(MANIFEST)
    assert plan["ds"]["leftUnderCap"] == c3.HARD_CAPS["ds"] - budget["alreadySpent"]["ds"]


def test_two_infra_failures_in_twelve_cells_halts_that_model(c3):
    verdict = c3.infra_halt({"ds": {"infraFailed": 2}, "gpt": {"infraFailed": 0}}, 12)
    assert verdict["stop"] is True and verdict["haltingModels"] == ["ds"]
    assert verdict["perModel"]["ds"]["share"] > 0.10
    assert verdict["perModel"]["gpt"]["halt"] is False


def test_one_infra_failure_in_twelve_does_not_halt(c3):
    verdict = c3.infra_halt({"ds": {"infraFailed": 1}, "gpt": {"infraFailed": 1}}, 12)
    assert verdict["stop"] is False
    assert verdict["perModel"]["ds"]["share"] == pytest.approx(1 / 12, abs=1e-5)


def test_the_two_models_are_never_averaged(c3):
    one = c3.infra_halt({"ds": {"infraFailed": 2}}, 12)
    both = c3.infra_halt({"ds": {"infraFailed": 2}, "gpt": {"infraFailed": 0}}, 12)
    assert one["stop"] is both["stop"] is True
    assert both["perModel"]["ds"]["planned"] == 12


def test_setup_task_and_infra_failures_are_four_different_classes(c3):
    taxonomy = c3.plan(MANIFEST)["failureTaxonomy"]
    assert set(taxonomy) == {"taskFailed", "infraFailed", "setupFailure", "blocked"}
    assert "zero-request" in taxonomy["setupFailure"]
    assert "never as a cell" in taxonomy["setupFailure"]
    assert "provider error after a request" in taxonomy["infraFailed"]


def test_the_stop_rules_and_checkpoint_are_stated(c3):
    payload = c3.plan(MANIFEST)
    rules = payload["budgetRules"]
    assert rules["infraHaltShare"] == 0.10
    assert rules["wallClock"]["stopOnNoProgressMinutes"] == 20
    assert any("request ceiling" in rule for rule in rules["stopRules"])
    assert "resume" in payload["checkpoint"]


def test_the_plan_prints_without_sending_anything(c3, capsys):
    assert c3.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert "4 tasks x 3 trials x 2 models = 24 cells" in out
    assert "3_zh_identity" in out and "6_zh_identity" in out
    assert "pool ds:" in out and "pool gpt-sol:" in out
    assert "not authorized:" in out


# ------------------------------------------------------------- the pack ids, when present
HAS_PACK = (pool.REPO_ROOT.parents[1] / ".venvs" / "bench-src" / "tau2-bench" / "data"
            / "tau2" / "multilingual" / "zh").is_dir()


@pytest.mark.skipif(not HAS_PACK, reason="needs the pinned tau2-bench checkout")
def test_the_pack_digests_and_canonical_ids_match(c3):
    ok, problems = c3.verify_pack(MANIFEST)
    assert ok, problems


def test_a_missing_pack_is_a_refusal_not_an_assumption(c3, tmp_path):
    """Either "the pack is not there" or "the files inside it are not" — both refuse."""
    ok, problems = c3.verify_pack(MANIFEST, pack_root=tmp_path)
    assert ok is False and problems
    assert any(("cannot be checked" in problem) or ("is missing" in problem)
               for problem in problems)


@pytest.mark.skipif(not HAS_PACK, reason="needs the pinned tau2-bench checkout")
def test_a_drifted_pack_digest_is_reported(c3, tmp_path):
    ok, problems = c3.verify_pack(MANIFEST, pack_root=tmp_path)
    assert ok is False


# --------------------------------------- P1-1: the budget is per provider pool, not per arm
def test_the_ds_pool_pays_the_agent_the_simulator_and_the_judge(c3):
    plan = c3.pool_budget(MANIFEST)
    ds = plan["ds"]
    assert ds["runs"] == {"dsAgentCells": 6, "simulatorCells": 12, "judgeCells": 12}
    assert ds["requests"] == 6 * 12 + 12 * 10 + 12 * 2 == 216
    assert ds["coversJudge"] is True
    gpt = plan["gpt-sol"]
    assert gpt["runs"] == {"gptAgentCells": 6} and gpt["requests"] == 72
    assert gpt["coversJudge"] is False


def test_the_judge_is_counted_on_the_ds_pool_and_never_hidden_in_the_agent_ceiling(c3):
    ds = c3.pool_budget(MANIFEST)["ds"]
    judge_only = ds["runs"]["judgeCells"] * MANIFEST["budget"]["perCellCaps"]["judgeRequests"]
    assert judge_only > 0
    assert ds["requests"] > ds["runs"]["dsAgentCells"] * \
        MANIFEST["budget"]["perCellCaps"]["agentRequests"], (
        "the DS pool is larger than the DS agent alone: that is the simulator plus the judge")


def test_a_pool_that_forgets_the_simulator_or_judge_is_refused(c3):
    broken = json.loads(json.dumps(MANIFEST))
    broken["budget"]["pools"]["ds"]["runs"]["judgeCells"] = 6   # only one arm's trials
    # either the request sum or the judge-coverage check refuses it; both mean the same thing
    with pytest.raises(c3.FrameError) as error:
        c3.pool_budget(broken)
    assert ("judge" in str(error.value)) or ("per-cell caps sum" in str(error.value))
    broken2 = json.loads(json.dumps(MANIFEST))
    broken2["budget"]["pools"]["ds"]["runs"]["simulatorCells"] = 6
    with pytest.raises(c3.FrameError):
        c3.pool_budget(broken2)


def test_an_arm_based_budget_is_refused_outright(c3):
    broken = json.loads(json.dumps(MANIFEST))
    broken["budget"]["byPool"] = False
    with pytest.raises(c3.FrameError) as error:
        c3.pool_budget(broken)
    assert "under-counts" in str(error.value)


def test_pool_ceilings_sit_above_the_estimate_and_under_the_remaining_cap(c3):
    for pool, cost in c3.pool_budget(MANIFEST).items():
        assert cost["tokensEstimated"] <= cost["tokensCeiling"] <= cost["leftUnderCap"], pool


def test_the_gpt_pool_may_not_carry_judges(c3):
    broken = json.loads(json.dumps(MANIFEST))
    broken["budget"]["pools"]["gpt-sol"]["runs"]["judgeCells"] = 12
    with pytest.raises(c3.FrameError):
        c3.pool_budget(broken)


# ------------------------------------- P1-2: "fresh" judge means a new request id with usage
def test_a_judge_call_with_a_new_id_and_usage_is_fresh(c3):
    verdict = c3.judge_freshness({"cell": {"role": "judge", "taskId": "3",
                                          "requestIds": ["r-new-1"],
                                          "usages": [{"input": 1800, "output": 40}]}})
    assert verdict["fresh"] == 1 and verdict["notFresh"] == []


def test_no_judge_call_is_uncertified_because_empty_communicate_info_makes_no_request(c3):
    """C1's real shape: airline task 0 has communicate_info = 0, so the evaluator returns []."""
    verdict = c3.judge_freshness({"cell": {"role": "judge", "taskId": "0",
                                          "requestIds": [], "usages": []}})
    assert verdict["fresh"] == 0
    assert "no judge request observed" in " ".join(verdict["perCell"]["cell"]["reasons"])
    assert "uncertified" in verdict["rule"]


def test_a_reused_request_id_is_not_fresh(c3):
    verdict = c3.judge_freshness(
        {"cell": {"role": "judge", "taskId": "3", "requestIds": ["r-old"],
                  "usages": [{"input": 10, "output": 2}]}},
        previous_ids={"r-old"})
    assert verdict["fresh"] == 0
    assert "reused verdict is not fresh" in " ".join(verdict["perCell"]["cell"]["reasons"])


def test_a_judge_call_without_usage_certifies_nothing(c3):
    verdict = c3.judge_freshness({"cell": {"role": "judge", "taskId": "3",
                                          "requestIds": ["r-new"], "usages": []}})
    assert verdict["fresh"] == 0
    assert "no usage" in " ".join(verdict["perCell"]["cell"]["reasons"])


def test_a_judge_call_not_bound_to_a_task_is_refused(c3):
    verdict = c3.judge_freshness({"cell": {"role": "judge", "taskId": None,
                                          "requestIds": ["r-new"],
                                          "usages": [{"input": 1, "output": 1}]}})
    assert verdict["fresh"] == 0
    assert "not bound" in " ".join(verdict["perCell"]["cell"]["reasons"])


def test_a_non_judge_role_cannot_certify_the_judge(c3):
    verdict = c3.judge_freshness({"cell": {"role": "simulator", "taskId": "3",
                                          "requestIds": ["r-new"],
                                          "usages": [{"input": 1, "output": 1}]}})
    assert verdict["fresh"] == 0
    assert "is not judge" in " ".join(verdict["perCell"]["cell"]["reasons"])


def test_the_freshness_mechanism_cites_the_official_source(c3):
    freshness = MANIFEST["judgeFreshness"]
    assert "evaluate_communicate_info" in freshness["whenTheJudgeActuallyRuns"]
    assert any("evaluator_communicate.py" in src for src in freshness["source"])
    assert "C1" in freshness["c1Misread"]
    assert "zero calls" in freshness["requirement"]


def test_a_task_without_communicate_info_cannot_be_a_judge_cell(c3):
    """The airline tasks were re-chosen for this reason; the rule is asserted, not remembered."""
    airline = MANIFEST["frame"]["tasks"]["airline"]
    assert all(task["communicateInfo"] >= 1 for task in airline), (
        "a task with zero communicate_info makes no judge call, so it cannot certify the judge")
    assert any("cannot produce a communicate-judge call" in item
               for item in [MANIFEST["frame"]["selectionRule"]])


def test_the_retail_tasks_are_blocked_with_a_cited_reason(c3):
    retail = MANIFEST["frame"]["tasks"]["retail"]
    assert all(task.get("blocked") for task in retail)
    reason = MANIFEST["frame"]["blockedReason"]["retail"]
    assert "evaluator_nl_assertions.py:118" in reason["source"]
    assert "outside the ds and gpt-sol pools" in reason["why"]
    assert "blocked" in reason["consequence"]
