"""The cache matrix and the cache probe, checked without a provider or a binary.

Task 3 asks for a real GPT/DeepSeek pairing over seven situations at k=3. What can be checked
*before* anybody spends money is what these tests check:

* the matrix says what it claims — each scenario moves exactly the identity keys it names, and
  a matrix that moved two at once is refused rather than compared;
* **missing evidence never becomes `ok`** (review P1-1): a transition without a predecessor, a
  request id, an epoch, a proven pair or an aligned cell is `not-exercised`/`unknown`;
* a role switch compares **two child roles** (P1-2), and concurrency requires requests of two
  *different* roles to overlap (P1-5);
* tap and ledger are joined by an exact shared number, never by position (P1-3);
* the endpoint and model a request really reached are checked against the plan (P1-4), and the
  matrix states its blockers so a real run cannot pretend they are absent (P2-1);
* the token ledger is the per-request ledger, deduped by `requestId`, with the tap counts
  printed beside it (P2-3);
* an absent cache field is `unknown` — never `0`, and never a hit derived from a local digest.

Nothing here touches the network, spawns `pet-harness`, or reads an environment value except
the sentinels these tests set themselves.
"""
from __future__ import annotations

import json
import time

import pytest

from eval.lanes.real import cache_matrix as matrix_module
from eval.lanes.real import cache_probe as probe

#: What Task 3 names, and the only scenarios this matrix may contain.
SEVEN = {"same-role-append", "task-switch", "role-switch", "model-switch",
         "permissions-tools-switch", "post-compaction", "fish-school-concurrent"}

#: The seven Task-3 situations plus the DeepSeek append scenario the result review required.
ALL_SCENARIOS = SEVEN | {"ds-same-role-append"}

ALIGNED = {"aligned": True}


@pytest.fixture(scope="module")
def matrix():
    return matrix_module.load_matrix(matrix_module.DEFAULT_MATRIX)


# ------------------------------------------------------------------ the matrix itself
def test_the_matrix_covers_the_seven_situations(matrix):
    ids = [scenario["id"] for scenario in matrix["scenarios"]]
    assert set(ids) == ALL_SCENARIOS, ids
    assert len(ids) == len(set(ids)), "a scenario appears twice"
    assert matrix["k"] >= matrix_module.MIN_K


def test_each_scenario_moves_exactly_the_identity_keys_it_declares(matrix):
    for scenario in matrix["scenarios"]:
        rows = matrix_module.identity_deltas(matrix, scenario)
        assert rows[0]["holds"] is None, "turn 1 has no predecessor"
        for row in rows[1:]:
            assert row["holds"] is True, (scenario["id"], row)


def test_the_declared_axes_are_the_ones_task3_asks_about(matrix):
    declared = {scenario["id"]: [row["actual"] for row in
                                 matrix_module.identity_deltas(matrix, scenario)][1:]
                for scenario in matrix["scenarios"]}
    assert declared["model-switch"] == [["model", "profileFile"]]
    assert declared["role-switch"] == [["role"]]
    assert declared["permissions-tools-switch"] == [["approval"], ["tools"]]
    assert declared["same-role-append"] == [[], []], "an append may not move identity"
    assert declared["task-switch"] == [[]], "a task change is content, not identity"


def test_only_the_model_switch_cell_takes_a_new_tap_per_turn(matrix):
    """A loopback tap's port is part of the endpoint the epoch names, so a fresh tap per turn
    moves `endpoint` and turns a good append into a false identity change. The matrix says
    which cells may do that, and validation refuses the combination."""
    flags = {scenario["id"]: scenario["endpointChangesPerTurn"]
             for scenario in matrix["scenarios"]}
    assert flags["model-switch"] is True
    assert all(value is False for key, value in flags.items() if key != "model-switch")


def test_a_cell_that_must_keep_its_identity_cannot_take_a_new_tap_per_turn(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    for scenario in broken["scenarios"]:
        if scenario["id"] == "same-role-append":
            scenario["endpointChangesPerTurn"] = True
    problems = matrix_module.validate_matrix(broken)
    assert any("cannot take a new tap per turn" in problem for problem in problems), problems


def test_endpointChangesPerTurn_must_be_a_boolean(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken["scenarios"][0].pop("endpointChangesPerTurn")
    problems = matrix_module.validate_matrix(broken)
    assert any("endpointChangesPerTurn must be true or false" in problem
               for problem in problems), problems


def test_a_matrix_that_moves_two_axes_at_once_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    for scenario in broken["scenarios"]:
        if scenario["id"] == "model-switch":
            scenario["turns"][1]["role"] = "executor"
    problems = matrix_module.validate_matrix(broken)
    assert any("model-switch" in problem and "also moves" in problem for problem in problems), (
        problems)


def test_k_below_the_comparison_minimum_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken["k"] = 1
    problems = matrix_module.validate_matrix(broken)
    assert any("k is 1" in problem for problem in problems), problems


def test_an_append_that_changes_identity_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    for scenario in broken["scenarios"]:
        if scenario["id"] == "same-role-append":
            scenario["turns"][1]["transition"] = {"expected": "append", "changes": ["model"]}
    problems = matrix_module.validate_matrix(broken)
    assert any("an append cannot change identity keys" in problem for problem in problems)


# ------------------------------------------------------------------------ the commands
def test_the_plan_builds_a_command_per_turn_and_nothing_spends(matrix, tmp_path):
    plan = matrix_module.plan_document(matrix, out_root=tmp_path, label="dry",
                                       endpoint="proxy", binary="pet-harness.exe")
    assert plan["k"] == matrix["k"]
    assert len(plan["cells"]) == len(ALL_SCENARIOS) * matrix["k"]
    for cell in plan["cells"]:
        assert len(plan["commands"][cell["cellId"]]) == len(cell["turns"])
    first = next(iter(plan["commands"].values()))[0]["argv"]
    for required in ("run", "--root", "--workspace", "--profile", "--provider", "--model",
                     "--base-url", "--api-key-env", "--model-config", "--task",
                     "--max-requests", "--max-tokens", "--max-wall-clock-ms", "--approval",
                     "--exec-tier"):
        assert required in first, (required, first)
    assert first[first.index("--base-url") + 1] == matrix_module.TAP_PLACEHOLDER
    assert first[first.index("--profile") + 1] == matrix["harnessProfile"]
    assert plan["projected"]["requestsCeiling"] == plan["projected"]["turns"] * (
        matrix["budgets"]["maxRequests"] + 1)
    assert plan["note"].startswith("dry run")


def test_every_planned_turn_states_the_model_and_endpoint_it_expects(matrix, tmp_path):
    """Review P1-4: the plan has to carry what the wire will be compared against."""
    plan = matrix_module.plan_document(matrix, out_root=tmp_path, label="dry",
                                       endpoint="proxy", binary="pet-harness.exe")
    for cell in plan["cells"]:
        for turn in cell["turns"]:
            expectations = turn["expectations"]
            assert expectations["model"] == turn["identity"]["model"]
            assert expectations["endpointHost"], "a turn must know the host it is aimed at"
    switch = next(cell for cell in plan["cells"] if cell["scenario"] == "model-switch")
    hosts = {turn["expectations"]["endpointHost"] for turn in switch["turns"]}
    assert len(hosts) == 2, f"a model switch must name two endpoints, saw {hosts}"


def test_the_plan_carries_no_credential_value(matrix, tmp_path, monkeypatch):
    sentinel = "sentinel-value-that-must-not-appear-9f3a"
    monkeypatch.setenv("PET_EVAL_GPT_SOL_KEY", sentinel)
    monkeypatch.setenv("PET_EVAL_DS_KEY", sentinel)
    plan = matrix_module.plan_document(matrix, out_root=tmp_path, label="dry",
                                       endpoint="proxy", binary="pet-harness.exe")
    rendered = json.dumps(plan, ensure_ascii=False)
    assert sentinel not in rendered, "a credential value reached the plan"
    assert "PET_EVAL_GPT_SOL_KEY" in rendered, "the variable's *name* is what a plan carries"


def test_the_connection_key_name_is_the_one_the_harness_asked_for(matrix):
    """The name is derived here, and it was observed: the harness refused a role child with
    `the harness reads it from the PET_HARNESS_CONN_KEY_52AA2EC74EC978A5 environment
    variable`. Two independent spellings of one rule agreeing is the check."""
    assert matrix_module.credential_env_name("conn:main") == (
        "PET_HARNESS_CONN_KEY_52AA2EC74EC978A5")
    assert matrix_module.credential_env_name("conn:other") != (
        matrix_module.credential_env_name("conn:main"))
    names = matrix_module.connection_key_envs(matrix)
    assert names == {"conn:main": "PET_HARNESS_CONN_KEY_52AA2EC74EC978A5"}


def test_a_task_document_declares_how_the_work_is_judged(matrix):
    """A turn with no verification can only end `delivered_unverified`, which the turn gate
    refuses — so every submission states the mode that judges it."""
    document = matrix_module.task_document(matrix, {"turn": 1, "task": "hello"})
    assert document["verification"] == matrix["turnVerification"] == {"mode": "artifacts"}
    without = json.loads(json.dumps({key: value for key, value in matrix.items()
                                     if not key.startswith("_")}))
    without.pop("turnVerification")
    assert "verification" not in matrix_module.task_document(without,
                                                             {"turn": 1, "task": "hello"})


def test_every_matrix_task_asks_for_the_artifact_it_is_judged_by(matrix):
    for scenario in matrix["scenarios"]:
        for turn in scenario["turns"]:
            expected = f"out/answer-{int(turn['turn'])}.txt"
            assert expected in turn["task"], (scenario["id"], turn["turn"], turn["task"][:120])


def test_a_denied_turn_is_judged_by_a_command_not_by_writing(matrix, tmp_path):
    """`approval: deny` forbids the write, so an artifacts verification could never pass there;
    the deny turns are judged by a command over the tree instead."""
    cells = matrix_module.planned_cells(matrix, out_root=tmp_path, label="x")
    cell = next(item for item in cells
                if item["scenario"] == "permissions-tools-switch" and item["repetition"] == 1)
    documents = [matrix_module.task_document(matrix, turn) for turn in cell["turns"]]
    assert documents[0]["verification"] == {"mode": "artifacts"}
    for document in documents[1:]:
        verification = document["verification"]
        assert verification["mode"] == "command"
        assert verification["command"][:2] == ["python", "-c"]
        assert "out/answer-1.txt" in verification["command"][2]
        assert verification["expectExitCode"] == 0


def test_a_turn_level_verification_is_validated(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    for scenario in broken["scenarios"]:
        if scenario["id"] == "task-switch":
            scenario["turns"][0]["verification"] = {"mode": "command"}
    problems = matrix_module.validate_matrix(broken)
    assert any("needs a non-empty argv" in problem for problem in problems), problems
    broken2 = json.loads(json.dumps({key: value for key, value in matrix.items()
                                     if not key.startswith("_")}))
    for scenario in broken2["scenarios"]:
        if scenario["id"] == "task-switch":
            scenario["turns"][0]["verification"] = {"mode": "vibes"}
    assert any("is not one of" in problem
               for problem in matrix_module.validate_matrix(broken2))


def test_the_scripted_answer_writes_the_artifact_so_the_check_can_pass():
    from pathlib import Path

    module = _runner()
    cell = {"turns": [{"turn": 1, "taskChildren": 0,
                       "identity": {"profileFile": "gpt-sol", "role": ""}}]}
    script = module._fake_script(cell, Path("C:/tmp/ws"))
    writes = [call for item in script for call in (item.get("toolCalls") or [])
              if call.get("name") == "fs.write"]
    assert writes, script
    assert writes[0]["arguments"]["path"].replace("\\", "/").endswith(
        "C:/tmp/ws/out/answer-1.txt"), writes[0]["arguments"]["path"]


def test_a_turn_is_a_task_document_without_a_host_transcript(matrix):
    """The store holds the session's transcript; a host transcript on top would send it twice."""
    document = matrix_module.task_document(matrix, {"turn": 1, "task": "hello"})
    assert set(document) == {"text", "sessionId", "branchId", "verification"}
    assert document["text"] == "hello"
    padded = matrix_module.task_document(matrix, {"turn": 1, "task": "hello",
                                                  "paddingChars": 400})
    assert len(padded["text"]) >= 400 and padded["text"].endswith("hello")


# ------------------------------------------------------------------------ the blockers
def test_both_product_blockers_are_recorded_as_no_longer_standing(matrix):
    """`CACHE-IDENTITY-SNAPSHOT-ASTRA-REVIEW.md` closed both: endpoint/connection enter the
    epoch, and the one-shot projection was an eval-side misobservation. A closure has to be a
    claim with a reference, and it must not need an acknowledgement to start a run."""
    blockers = {blocker["id"]: blocker for blocker in matrix_module.declared_blockers(matrix)}
    assert set(blockers) == {"endpoint-identity-gap",
                             "no-durable-prefix-assertion-in-one-shot-run"}
    assert blockers["endpoint-identity-gap"]["state"] == "closed"
    assert blockers["no-durable-prefix-assertion-in-one-shot-run"]["state"] == (
        "eval-misobservation")
    for blocker in blockers.values():
        assert blocker["state"] in matrix_module.CLOSED_STATES
        assert blocker["closedBy"], "a closure names the review that closed it"
        assert blocker["evidence"], "a closure lists the evidence a reader can follow"
        assert blocker["owner"] and blocker["blocks"] and blocker["what"]
    assert matrix_module.unresolved_blockers(matrix, []) == [], (
        "a closed blocker must not require --ack-blocker")


def test_a_matrix_without_blockers_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken.pop("blockers")
    assert any("blockers is missing" in problem
               for problem in matrix_module.validate_matrix(broken))


def test_a_closed_blocker_without_a_reference_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken["blockers"][0]["state"] = "closed"
    broken["blockers"][0].pop("closedBy")
    broken["blockers"][0].pop("evidence")
    problems = matrix_module.validate_matrix(broken)
    assert any("without closedBy" in problem for problem in problems), problems
    assert any("without evidence" in problem for problem in problems), problems


def test_an_unknown_blocker_state_is_refused(matrix):
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken["blockers"][0]["state"] = "fixed-maybe"
    problems = matrix_module.validate_matrix(broken)
    assert any("is not one of" in problem for problem in problems), problems


def test_an_open_blocker_still_refuses_the_run_without_an_acknowledgement(matrix):
    """Re-opening one keeps the gate alive: a claim of closure cannot be typed quietly."""
    broken = json.loads(json.dumps({key: value for key, value in matrix.items()
                                    if not key.startswith("_")}))
    broken["blockers"][0]["state"] = "open"
    broken["blockers"][0].pop("closedBy", None)
    broken["blockers"][0].pop("evidence", None)
    standing = matrix_module.unresolved_blockers(broken, [])
    assert [blocker["id"] for blocker in standing] == ["endpoint-identity-gap"]
    assert matrix_module.unresolved_blockers(broken, ["endpoint-identity-gap"]) == []
    summary = matrix_module.blocker_summary(broken)
    assert summary["open"] == ["endpoint-identity-gap"]


# ------------------------------------------------------------- the real-run command shape
def _parser():
    import importlib

    module = importlib.import_module("eval.lanes.real.run_cache_matrix")
    return module, module.build_parser()


def test_the_documented_command_parses_without_a_global_upstream():
    """Review P1-4: the report's command must be executable as written. Each turn uses the
    profile's own baseUrl, so `--upstream` is an override, not a requirement."""
    _module, parser = _parser()
    args = parser.parse_args(["--execute", "--endpoint", "proxy", "--out", "runs/cache",
                              "--label", "real"])
    assert args.upstream is None and args.execute is True
    assert args.ack_blocker == []


def test_a_supplementary_run_can_widen_the_per_turn_ceiling_but_never_shrink_it():
    """A child reserves out of the parent's request circle, so a fish/role cell needs a wider
    pool than a solo cell; the switch exists for that and is refused when it would narrow."""
    module, parser = _parser()
    args = parser.parse_args(["--execute", "--endpoint", "proxy", "--max-requests", "16",
                              "--scenarios", "role-switch"])
    assert args.max_requests == 16
    matrix = matrix_module.load_matrix()
    widened = module._apply_budget_override(matrix, 16)
    assert widened["budgets"]["maxRequests"] == 16
    assert matrix["budgets"]["maxRequests"] == 4, "the matrix document must not be mutated"
    import pytest

    with pytest.raises(module.RunError):
        module._apply_budget_override(matrix, 2)
    assert module._apply_budget_override(matrix, None) is matrix


def test_a_supplementary_plan_states_its_own_ceiling(tmp_path):
    module, parser = _parser()
    args = parser.parse_args(["--max-requests", "16", "--out", str(tmp_path), "--label", "s",
                              "--scenarios", "task-switch,role-switch,fish-school-concurrent"])
    matrix = matrix_module.load_matrix()
    matrix = module._filter_scenarios(matrix, ["task-switch", "role-switch",
                                               "fish-school-concurrent"])
    matrix = module._apply_budget_override(matrix, args.max_requests)
    plan = matrix_module.plan_document(matrix, out_root=tmp_path, label="s",
                                       endpoint="proxy", binary="pet-harness.exe")
    assert len(plan["cells"]) == 9
    assert plan["projected"]["turns"] == 15
    assert plan["projected"]["requestsCeiling"] == 15 * (16 + 1) == 255
    assert plan["projected"]["withinCeiling"] is True


def test_the_override_and_the_acknowledgements_are_accepted_and_recorded():
    _module, parser = _parser()
    args = parser.parse_args(["--execute", "--endpoint", "proxy",
                              "--upstream", "https://www.poke2api.com/v1",
                              "--ack-blocker", "endpoint-identity-gap"])
    assert args.upstream == "https://www.poke2api.com/v1"
    assert args.ack_blocker == ["endpoint-identity-gap"]


def test_each_profile_names_its_own_upstream_and_the_override_wins(matrix):
    module, _parser_instance = _parser()
    from eval import profile as profile_module

    profiles = {name: profile_module.load_profile(name) for name in ("gpt-sol", "ds-flash")}
    rows = module.upstream_rows(profiles=profiles, override=None, need_host=True)
    by_check = {row["check"]: row for row in rows}
    assert "www.poke2api.com" in by_check["upstream:gpt-sol"]["detail"]
    assert "api.deepseek.com" in by_check["upstream:ds-flash"]["detail"]
    override = module.upstream_rows(profiles=profiles, override="https://mirror.invalid/v1",
                                   need_host=True)
    assert all("mirror.invalid" in row["detail"] for row in override)


# ------------------------------------------------------------------ provider readings
def test_the_openai_chat_spelling_is_read():
    facts = probe.provider_cache({"prompt_tokens_details": {"cached_tokens": 704}},
                                 protocol="openai_chat")
    assert facts["reported"] is True
    assert facts["cachedInputTokens"] == 704


def test_the_deepseek_spelling_states_hit_and_miss():
    facts = probe.provider_cache({"prompt_cache_hit_tokens": 512,
                                  "prompt_cache_miss_tokens": 64}, protocol="deepseek")
    assert (facts["reported"], facts["cachedInputTokens"], facts["missTokens"]) == (
        True, 512, 64)


def test_the_responses_spelling_is_read():
    facts = probe.provider_cache({"input_tokens_details": {"cached_tokens": 128}},
                                 protocol="responses")
    assert facts["cachedInputTokens"] == 128


def test_a_missing_cache_field_is_unknown_and_not_zero():
    for protocol, usage in (("openai_chat", {"prompt_tokens": 900, "completion_tokens": 8}),
                            ("deepseek", {"prompt_tokens": 900}),
                            ("responses", {})):
        facts = probe.provider_cache(usage, protocol=protocol)
        assert facts["reported"] is False, protocol
        assert facts["cachedInputTokens"] is None, protocol
        assert facts["cachedInputTokens"] != 0, "an absent field is not a zero"
        assert facts["why"], "an unknown must say why it is unknown"


def test_a_protocol_is_chosen_by_the_response_shape_not_only_the_adapter():
    assert probe.protocol_of("openai", {"prompt_tokens_details": {"cached_tokens": 1}}) == (
        "openai_chat")
    assert probe.protocol_of("openai", {"prompt_cache_hit_tokens": 1}) == "deepseek"


def test_the_tap_wins_and_the_ledger_is_the_fallback_with_its_source_named():
    from_tap = probe.provider_facts(tap_usage={"prompt_tokens_details": {"cached_tokens": 32}},
                                    ledger_usage={"prompt_tokens_details":
                                                  {"cached_tokens": 32}},
                                    protocol="openai_chat")
    assert from_tap["source"] == "tap"
    fallback = probe.provider_facts(tap_usage=None,
                                    ledger_usage={"prompt_tokens_details":
                                                  {"cached_tokens": 32}},
                                    protocol="openai_chat")
    assert fallback["source"] == "harness-ledger"
    assert "harness' own parse" in fallback["why"]
    neither = probe.provider_facts(tap_usage=None, ledger_usage=None, protocol="openai_chat")
    assert neither["reported"] is False and neither["source"] == "none"


# ---------------------------------------------------------------------- the bytes
def _body(messages, tools=None, model="gpt-6.2-sol"):
    return {"model": model, "messages": messages, "tools": tools or [],
            "stream": True}


def test_an_appended_prompt_is_an_extension_and_a_rewritten_one_is_not():
    first = _body([{"role": "system", "content": "rules"},
                   {"role": "user", "content": "one"}])
    appended = _body([{"role": "system", "content": "rules"},
                      {"role": "user", "content": "one"},
                      {"role": "assistant", "content": "two"},
                      {"role": "user", "content": "three"}])
    rewritten = _body([{"role": "system", "content": "rules"},
                       {"role": "user", "content": "one, rewritten"}])
    assert probe.prefix_relation(first, appended)["extends"] is True
    relation = probe.prefix_relation(first, rewritten)
    assert relation["extends"] is False
    assert relation["lostPrefixTokensEstimate"] > 0
    assert relation["estimatorVersion"] == probe.ESTIMATOR_VERSION


def test_a_tool_table_that_changed_breaks_the_prefix_before_any_message():
    first = _body([{"role": "user", "content": "one"}],
                  tools=[{"function": {"name": "fs.read"}}])
    second = _body([{"role": "user", "content": "one"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "two"}],
                   tools=[{"function": {"name": "fs.read"}},
                          {"function": {"name": "test.sleep"}}])
    relation = probe.prefix_relation(first, second)
    assert relation["toolsIdentical"] is False
    assert relation["extends"] is False


# ------------------------------------- the paired path, proven end to end on fixtures
def _paired_evidence(second_body_messages, *, cached=0, epochs=("epoch:a", "epoch:a")):
    """Two turns, one request each, paired by their input token count."""
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0, "exitCode": 0, "terminalState": "delivered"},
             {"turn": 2, "turnId": "turn:2", "startedAt": T0 + 3.0, "finishedAt": T0 + 4.0,
              "tapClosedAt": T0 + 5.0, "exitCode": 0, "terminalState": "delivered"}]
    ledger = [_ledger(1, 900, epoch=epochs[0], turn_id="turn:1"),
              _ledger(2, 1200, epoch=epochs[1], turn_id="turn:2")]
    first_body = {"model": "gpt-6.2-sol",
                  "messages": [{"role": "system", "content": "rules"},
                               {"role": "user", "content": "one"}],
                  "tools": []}
    second_body = {"model": "gpt-6.2-sol", "messages": second_body_messages, "tools": []}
    wire = [
        {"n": 1, "method": "POST", "receivedAt": T0 + 0.2, "finishedAt": T0 + 0.6,
         "status": 200, "sawAuthorization": True, "body": first_body,
         "usage": {"prompt_tokens": 900, "completion_tokens": 5,
                   "prompt_tokens_details": {"cached_tokens": 0}}},
        {"n": 2, "method": "POST", "receivedAt": T0 + 3.2, "finishedAt": T0 + 3.6,
         "status": 200, "sawAuthorization": True, "body": second_body,
         "usage": {"prompt_tokens": 1200, "completion_tokens": 5,
                   "prompt_tokens_details": {"cached_tokens": cached}}},
    ]
    cell = {"cellId": "same-role-append-r1", "scenario": "same-role-append",
            "repetition": 1,
            "turns": [{"turn": 1, "turnId": "turn:1",
                       "expectations": {"model": "gpt-6.2-sol",
                                        "endpointHost": "www.poke2api.com"}},
                      {"turn": 2, "turnId": "turn:2",
                       "transition": {"expected": "append", "changes": []},
                       "expectations": {"model": "gpt-6.2-sol",
                                        "endpointHost": "www.poke2api.com"}}]}
    evidence = probe.build_cell_evidence(cell=cell, turns=turns, ledger_rows=ledger,
                                         wire_rows=wire, compactions=[], projections=[],
                                         children=[])
    for row in evidence["requests"]:
        row["upstreamHost"] = "www.poke2api.com"
    return cell, evidence


def test_a_paired_append_that_the_provider_did_not_cache_ends_as_a_provider_miss():
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one"},
         {"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}],
        cached=0)
    assert all(row["pairing"] == "paired" for row in evidence["requests"])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["transitions"][0]["status"] == "provider-miss", verdict["transitions"]
    assert verdict["status"] == "provider-miss"


def test_a_paired_append_that_rewrote_an_earlier_message_is_a_local_defect():
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one, rewritten"}],
        cached=0)
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["transitions"][0]["status"] == "local-prefix-broken", verdict["transitions"]


def test_a_paired_append_the_provider_did_cache_is_ok():
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one"},
         {"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}],
        cached=512)
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "ok", verdict


def test_a_tap_that_records_no_usage_cannot_be_paired_and_says_so():
    """The scripted endpoint writes no usage to its wire, so no correspondence is provable —
    the compliant answer is `unpaired`, and the cell says why instead of guessing."""
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one"},
         {"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}])
    for row in evidence["requests"]:
        if row["wireN"] is not None:
            row["pairing"] = "unpaired"
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] in ("unknown", "not-exercised")
    assert any(row["status"] in ("unknown", "not-exercised")
               for row in verdict["transitions"])


# ------------------------------------------------------- tap/ledger pairing (P1-3)
#: Seconds for the tap's clock, milliseconds for the ledger's — the two units the real run
#: produces, so the tests exercise the conversion instead of papering over it.
T0 = 1000.0


def _wire(n, prompt_tokens, *, model="gpt-6.2-sol", tools="sha256:tools-a"):
    return {"n": n, "method": "POST", "receivedAt": T0 + n, "finishedAt": T0 + 0.5 + n,
            "status": 200, "sawAuthorization": True,
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 5,
                      "prompt_tokens_details": {"cached_tokens": 0}},
            "body": {"model": model, "messages": [{"role": "user", "content": f"m{n}"}],
                     "tools": [{"function": {"name": tools}}]}}


def _ledger(n, prompt_tokens, *, epoch="epoch:a", request_id=None, kind="answer",
            turn_id="turn:1", session="session:cache-real"):
    return {"turnId": turn_id, "sessionId": session, "branchId": "branch:main",
            "recordedAtMs": T0 * 1000.0 + n * 1000.0, "requestId": request_id or f"request:{n}",
            "epochId": epoch, "attempt": 1, "requestKind": kind,
            "usage": {"inputTokens": prompt_tokens, "outputTokens": 5,
                      "cachedInputTokens": 0, "usageSource": "provider_reported"},
            "cache": None, "estimated": None, "missing": None,
            "providerRawPreview": json.dumps({"prompt_tokens": prompt_tokens,
                                              "completion_tokens": 5,
                                              "prompt_tokens_details": {"cached_tokens": 0}})}


def test_pairing_joins_on_the_input_token_count_not_on_position():
    """Equal counts in a different order must still pair correctly — and if the numbers were
    equal too, the pairing would be refused rather than guessed (next test)."""
    ledger = [_ledger(1, 900), _ledger(2, 950)]
    wire = [_wire(1, 950), _wire(2, 900)]
    pairing = probe._strict_pairs(ledger, wire)
    assert pairing["basis"] == "inputTokens-unique"
    joined = {(left["requestId"] if left else None): right["n"]
              for left, right in pairing["rows"]}
    assert joined == {"request:1": 2, "request:2": 1}, joined


def test_two_requests_with_one_input_count_are_unpaired_rather_than_mis_paired():
    ledger = [_ledger(1, 900), _ledger(2, 900)]
    wire = [_wire(1, 900), _wire(2, 900)]
    pairing = probe._strict_pairs(ledger, wire)
    assert pairing["basis"] == "inputTokens-ambiguous"
    assert all(right is None for left, right in pairing["rows"] if left)
    assert pairing["ambiguous"], "the ambiguity must name the rows it could not separate"


def test_a_count_mismatch_leaves_every_request_unpaired():
    pairing = probe._strict_pairs([_ledger(1, 900)], [_wire(1, 900), _wire(2, 950)])
    assert pairing["basis"] == "count-mismatch"
    assert all(right is None for left, right in pairing["rows"] if left), (
        "a booked request must not be paired when the tap saw a different number of them")


def test_a_retried_request_is_named_as_a_retry_and_still_unpaired():
    """Three HTTP attempts and one ledger row is a retry, not three requests and not a pair."""
    wire = [_wire(1, 1200), _wire(2, 1200), _wire(3, 1200)]
    pairing = probe._strict_pairs([_ledger(1, 1200)], wire)
    assert pairing["basis"] == "count-mismatch"
    assert pairing["retrySuspected"] is True
    assert all(right is None for left, right in pairing["rows"] if left)


def test_a_request_without_an_input_count_on_the_wire_is_not_paired():
    wire = _wire(1, 900)
    wire["usage"] = {"completion_tokens": 5}
    pairing = probe._strict_pairs([_ledger(1, 900)], [wire])
    assert pairing["basis"] == "inputTokens-incomplete"


def _cell_with_turns(*turns):
    return {"cellId": "c", "scenario": "same-role-append", "repetition": 1,
            "turns": list(turns)}


def test_a_child_that_arrives_after_the_parent_exits_is_still_that_turns_child():
    """Review P1-3: the window ends when the tap closes, not when the parent process exits."""
    turns = [{"turn": 1, "startedAt": T0, "finishedAt": T0 + 1.0, "tapClosedAt": T0 + 3.0}]
    wire = [dict(_wire(1, 900), receivedAt=T0 + 2.5, finishedAt=T0 + 2.9)]
    evidence = probe.build_cell_evidence(
        cell=_cell_with_turns(*turns), turns=turns,
        ledger_rows=[_ledger(1, 900)], wire_rows=wire, compactions=[], projections=[],
        children=[])
    assert evidence["alignment"]["unattributedWireRequests"] == 0
    assert evidence["requests"][0]["turn"] == 1
    assert evidence["requests"][0]["pairing"] == "paired"


def test_a_request_after_the_tap_closed_is_unattributed_not_attached_to_the_nearest_turn():
    turns = [{"turn": 1, "startedAt": T0, "finishedAt": T0 + 1.0, "tapClosedAt": T0 + 3.0}]
    wire = [dict(_wire(1, 900), receivedAt=T0 + 4.0, finishedAt=T0 + 4.2)]
    evidence = probe.build_cell_evidence(
        cell=_cell_with_turns(*turns), turns=turns, ledger_rows=[_ledger(1, 900)],
        wire_rows=wire, compactions=[], projections=[], children=[])
    assert evidence["alignment"]["unattributedWireRequests"] == 1
    assert all(row["wireN"] is None for row in evidence["requests"]), (
        "a request that arrived after the tap closed is never attached to the nearest turn")
    assert all(row["pairing"] == "unpaired" for row in evidence["requests"])


# ------------------------------- the projection payload's real shape (live-run finding)
def _projection_payload(epoch, *, role="", session="session:cache-real", model="gpt-6.2-sol",
                        tools="sha256:tools-a", extends=True):
    """The shape `context_projection` really has: identity inside `projection`, assertion beside."""
    return {"epochId": epoch,
            "projection": {"epochId": epoch,
                           "epochIdentity": {"profileId": "profile:cache-real",
                                             "provider": "openai-compatible:" + model,
                                             "model": model, "roleId": role,
                                             "sessionId": session, "branchId": "branch:main",
                                             "contextRevision": 1,
                                             "toolSchema": {"digest": tools,
                                                            "toolNames": ["task.spawn"]}},
                           "systemPromptDigest": "sha256:sys",
                           "summaryDigest": None,
                           "prefixRecords": [{"index": 0}],
                           "prefixDigest": "sha256:prefix"},
            "assertion": {"verdict": "ok", "epochRelation": "same_epoch",
                          "comparison": {"messagePrefix": {"isPrefix": extends,
                                                           "comparedMessages": 1,
                                                           "firstDivergentIndex": None}},
                          "violations": [], "cacheLoss": None}}


def test_identity_comes_from_the_payload_inside_the_projection_object():
    """The live run proved the point: reading `epochIdentity` off the payload instead of off
    `payload["projection"]` silently made every identity field None, and two spawned role
    children were attributed to the parent."""
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0, "tapUpstreamHost": "www.poke2api.com"}]
    ledger = [_ledger(1, 900, epoch="epoch:child", request_id="request:child",
                      turn_id="turn:1", session="session:cache-real--0001")]
    children = [{"task_id": "task:1", "child_session_id": "session:cache-real--0001",
                 "role_id": "executor", "role_kind": "executor"}]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "role-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=ledger, wire_rows=[_wire(1, 900)],
        compactions=[], projections=[_projection_payload("epoch:child", role="executor",
                                                         session="session:cache-real--0001")],
        children=children)
    row = evidence["requests"][0]
    assert row["identitySource"] == "context_projection"
    assert row["identity"]["roleId"] == "executor", row["identity"]
    assert row["identity"]["sessionId"] == "session:cache-real--0001"
    assert row["identity"]["toolSchemaDigest"] == "sha256:tools-a"
    assert row["chain"] == "child:executor"
    assert row["durablePrefix"]["verdict"] == "ok"
    assert row["durablePrefix"]["extends"] is True


def test_each_request_of_one_epoch_gets_its_own_assertion():
    """Three requests share an epoch; only the restarted turns write an assertion. Keeping the
    first payload per epoch discarded exactly those (live-run finding)."""
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0},
             {"turn": 2, "turnId": "turn:2", "startedAt": T0 + 3.0, "finishedAt": T0 + 4.0,
              "tapClosedAt": T0 + 5.0},
             {"turn": 3, "turnId": "turn:3", "startedAt": T0 + 6.0, "finishedAt": T0 + 7.0,
              "tapClosedAt": T0 + 8.0}]
    ledger = [_ledger(1, 900, epoch="epoch:one", turn_id="turn:1"),
              _ledger(2, 1000, epoch="epoch:one", turn_id="turn:2"),
              _ledger(3, 1100, epoch="epoch:one", turn_id="turn:3")]
    first = _projection_payload("epoch:one", extends=None)
    first["assertion"] = None
    projections = [first,
                   _projection_payload("epoch:one", extends=True),
                   _projection_payload("epoch:one", extends=True)]
    wire = [
        {"n": 1, "method": "POST", "receivedAt": T0 + 0.2, "finishedAt": T0 + 0.6,
         "status": 200, "body": {"model": "gpt-6.2-sol", "messages": [{"role": "user",
                                                                      "content": "0"}],
                                 "tools": []},
         "usage": {"prompt_tokens": 900, "prompt_tokens_details": {"cached_tokens": 0}}},
        {"n": 2, "method": "POST", "receivedAt": T0 + 3.2, "finishedAt": T0 + 3.6,
         "status": 200, "body": {"model": "gpt-6.2-sol",
                                 "messages": [{"role": "user", "content": "0"},
                                              {"role": "assistant", "content": "1"},
                                              {"role": "user", "content": "2"}], "tools": []},
         "usage": {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 640}}},
        {"n": 3, "method": "POST", "receivedAt": T0 + 6.2, "finishedAt": T0 + 6.6,
         "status": 200, "body": {"model": "gpt-6.2-sol",
                                 "messages": [{"role": "user", "content": "0"},
                                              {"role": "assistant", "content": "1"},
                                              {"role": "user", "content": "2"},
                                              {"role": "assistant", "content": "3"},
                                              {"role": "user", "content": "4"}], "tools": []},
         "usage": {"prompt_tokens": 1100, "prompt_tokens_details": {"cached_tokens": 704}}},
    ]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "same-role-append", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=ledger, wire_rows=wire, compactions=[],
        projections=projections, children=[])
    durable = [row["durablePrefix"] for row in evidence["requests"]]
    assert durable[0] is None, "the first request of a fresh run has no predecessor"
    assert durable[1] and durable[1]["extends"] is True
    assert durable[2] and durable[2]["extends"] is True
    assert [row["assertionPairing"] for row in evidence["requests"]] == (
        ["epoch-order", "epoch-order", "epoch-order"])


def test_an_epoch_whose_projection_count_disagrees_yields_no_assertion():
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0}]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[_ledger(1, 900, epoch="epoch:x", turn_id="turn:1")],
        wire_rows=[_wire(1, 900)], compactions=[],
        projections=[_projection_payload("epoch:x"), _projection_payload("epoch:x")],
        children=[])
    row = evidence["requests"][0]
    assert row["assertionPairing"] == "epoch-count-mismatch"
    assert row["durablePrefix"] is None
    assert row["identity"], "identity is per epoch and stays readable"


def test_a_projection_without_a_role_keeps_the_parent_chain():
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0}]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[_ledger(1, 900, epoch="epoch:p", turn_id="turn:1")],
        wire_rows=[_wire(1, 900)], compactions=[],
        projections=[_projection_payload("epoch:p")], children=[])
    assert evidence["requests"][0]["chain"] == "parent"


def test_the_tools_axis_is_compared_from_the_rows_own_digests():
    """`--test-tools` changes the tool table; if the digests are equal the epoch moved for a
    reason the request bytes do not support."""
    same = _verdict(expected="identity-change", changes=["tools"],
                    before=_request("epoch:a", tools="sha256:tools-a"),
                    after=_request("epoch:b", tools="sha256:tools-a"))
    assert same["status"] == "local-identity-not-propagated"
    assert same["facts"]["mismatch"] == "wire-tools-unchanged"
    moved = _verdict(expected="identity-change", changes=["tools"],
                     before=_request("epoch:a", tools="sha256:tools-a"),
                     after=_request("epoch:b", tools="sha256:tools-b"))
    assert moved["status"] == "ok"
    missing = _verdict(expected="identity-change", changes=["tools"],
                       before=_request("epoch:a", tools=None),
                       after=_request("epoch:b", tools="sha256:tools-b"))
    assert missing["status"] == "unknown"


def test_a_silent_supplier_keeps_the_local_truth_visible():
    """A compaction can be perfectly observed while the supplier reports no cache field; the
    status stays `unknown`, and `localFactsHold` says the local claim held."""
    verdict = _verdict(expected="compaction", compaction_between=True,
                       after=_request("epoch:b", cached=None, reported=False, extends=False),
                       prefix={"extends": False})
    assert verdict["status"] == "unknown"
    assert verdict["localFactsHold"] is True
    assert verdict["facts"]["localFactsHold"] is True


# ----------------------------------------------------------------- the classification
def _request(epoch, *, cached=None, reported=True, extends=None, turn=1, chain="parent",
             request_kind="answer", recorded=1000.0, kind="provider_reported",
             input_tokens=1000, request_id=None, pairing="paired", model="gpt-6.2-sol",
             tools="sha256:tools-a", role=None, session=None):
    return {
        "n": 1, "turn": turn, "chain": chain, "epochId": epoch,
        "requestId": request_id or f"request:{epoch}:{turn}",
        "requestKind": request_kind, "recordedAtMs": recorded, "pairing": pairing,
        "identity": {"roleId": role, "sessionId": session, "model": model,
                     "toolSchemaDigest": tools},
        "fingerprint": {"model": model, "toolsDigest": tools},
        "usage": {"inputTokens": input_tokens, "outputTokens": 10, "totalTokens": 1010,
                  "cachedInputTokens": cached, "source": kind},
        "provider": {"reported": reported, "cachedInputTokens": cached,
                     "source": "tap" if reported else "none"},
        "prefix": ({"extends": extends} if extends is not None else None),
        "durablePrefix": None,
        "ledgerCache": {"prefixEpochUnchanged": extends},
        "latencyMs": 10.0,
    }


def _verdict(**kwargs):
    defaults = {"expected": "append", "changes": [], "before": _request("epoch:a"),
                "after": _request("epoch:a", cached=100, extends=True),
                "compaction_between": False, "prefix": {"extends": True},
                "alignment": ALIGNED}
    defaults.update(kwargs)
    return probe.classify_transition(**defaults)


def test_an_intact_prefix_with_a_reported_hit_is_ok():
    assert _verdict()["status"] == "ok"


def test_an_intact_prefix_with_zero_cached_is_the_providers_miss():
    verdict = _verdict(after=_request("epoch:a", cached=0, extends=True))
    assert verdict["status"] == "provider-miss"
    assert verdict["providerJudged"] is True


def test_an_intact_prefix_with_no_cache_field_is_unknown_not_a_miss():
    verdict = _verdict(after=_request("epoch:a", cached=None, reported=False, extends=True))
    assert verdict["status"] == "unknown"
    assert verdict["causes"] == ["provider-reported-no-cache-field"]


def test_a_broken_prefix_is_a_local_defect_even_when_the_provider_also_missed():
    verdict = _verdict(after=_request("epoch:a", cached=0, extends=False),
                       prefix={"extends": False})
    assert verdict["status"] == "local-prefix-broken"


def test_an_append_that_moved_the_epoch_is_a_spurious_identity_change():
    verdict = _verdict(after=_request("epoch:b", cached=0, extends=True))
    assert verdict["status"] == "local-identity-spurious-change"


def test_an_identity_change_that_did_not_move_the_epoch_is_a_local_defect():
    verdict = _verdict(expected="identity-change", changes=["model"],
                       after=_request("epoch:a", cached=0, extends=True,
                                      model="deepseek-flash"))
    assert verdict["status"] == "local-identity-not-propagated"


def test_a_legal_identity_change_does_not_judge_the_provider():
    verdict = _verdict(expected="identity-change", changes=["model"],
                       after=_request("epoch:b", cached=0, extends=True,
                                      model="deepseek-flash"))
    assert verdict["status"] == "ok"
    assert verdict["providerJudged"] is False, (
        "a new identity is a new cache domain; its zero says nothing about a defect")


def test_a_compaction_that_never_happened_is_not_exercised():
    verdict = _verdict(expected="compaction", after=_request("epoch:b", cached=0),
                       compaction_between=False)
    assert verdict["status"] == "not-exercised"


def test_a_compaction_that_happened_must_have_moved_the_epoch():
    moved = _verdict(expected="compaction", after=_request("epoch:b", cached=0),
                     compaction_between=True)
    assert moved["status"] == "ok"
    unmoved = _verdict(expected="compaction", after=_request("epoch:a", cached=0),
                       compaction_between=True)
    assert unmoved["status"] == "local-identity-not-propagated"


# --------------------------------------------------- P1-1: missing evidence never passes
def test_an_identity_change_with_no_predecessor_request_is_not_exercised():
    verdict = probe.classify_transition(
        expected="identity-change", changes=["model"], before=None,
        after=_request("epoch:b"), compaction_between=False, prefix=None, alignment=ALIGNED)
    assert verdict["status"] == "not-exercised"
    assert verdict["causes"] == ["insufficient-evidence:before-request"]


def test_an_identity_change_with_no_successor_request_is_not_exercised():
    verdict = probe.classify_transition(
        expected="identity-change", changes=["model"], before=_request("epoch:a"), after=None,
        compaction_between=False, prefix=None, alignment=ALIGNED)
    assert verdict["status"] == "not-exercised"


def test_a_transition_with_no_epoch_on_either_side_is_unknown():
    verdict = _verdict(before=_request(None), after=_request(None, cached=0, extends=True))
    assert verdict["status"] == "unknown"
    assert "insufficient-evidence:before-epoch" in verdict["causes"]


def test_a_transition_without_a_request_id_is_unknown():
    missing = probe.classify_transition(
        expected="append", changes=[],
        before={**_request("epoch:a"), "requestId": None},
        after=_request("epoch:a", cached=0, extends=True),
        compaction_between=False, prefix={"extends": True}, alignment=ALIGNED)
    assert missing["status"] == "unknown"
    assert "insufficient-evidence:before-request-id" in missing["causes"]


def test_an_unpaired_request_cannot_produce_ok():
    verdict = _verdict(after=_request("epoch:a", cached=100, extends=True, pairing="unpaired"))
    assert verdict["status"] == "unknown"
    assert "insufficient-evidence:after-paired" in verdict["causes"]


def test_an_unaligned_cell_cannot_produce_ok():
    verdict = _verdict(alignment={"aligned": False})
    assert verdict["status"] == "unknown"
    assert "insufficient-evidence:tap-ledger-aligned" in verdict["causes"]


def test_an_append_with_no_prefix_comparison_at_all_is_unknown():
    verdict = _verdict(prefix=None, after=_request("epoch:a", cached=100, extends=None))
    assert verdict["status"] == "unknown"
    assert verdict["causes"] == ["no-prefix-comparison"]


def test_the_durable_assertion_can_stand_in_for_the_wire_comparison():
    after = _request("epoch:a", cached=100)
    after["durablePrefix"] = {"extends": True, "verdict": "ok"}
    verdict = _verdict(prefix=None, after=after)
    assert verdict["status"] == "ok"
    assert verdict["facts"]["prefixBasis"] == "durable-assertion"


def test_an_identity_change_whose_model_did_not_move_on_the_wire_is_not_propagated():
    verdict = _verdict(expected="identity-change", changes=["model"],
                       before=_request("epoch:a", model="gpt-6.2-sol"),
                       after=_request("epoch:b", model="gpt-6.2-sol"))
    assert verdict["status"] == "local-identity-not-propagated"
    assert verdict["facts"].get("mismatch") == "wire-model-unchanged"


def test_an_identity_change_whose_model_is_not_on_the_wire_is_unknown():
    verdict = _verdict(expected="identity-change", changes=["model"],
                       before=_request("epoch:a", model=None),
                       after=_request("epoch:b", model="deepseek-flash"))
    assert verdict["status"] == "unknown"
    assert verdict["causes"] == ["axis-unverifiable:model-not-on-the-wire"]


def test_an_approval_change_is_judged_by_the_epoch_and_says_it_is_not_wire_visible():
    verdict = _verdict(expected="identity-change", changes=["approval"],
                       after=_request("epoch:b", cached=0, extends=False))
    assert verdict["status"] == "ok"
    assert verdict["facts"]["axisObservable"] is False
    assert verdict["facts"]["axesChecked"] == ["epoch-only:approval"]


def test_a_compaction_compared_against_its_own_summary_ask_is_unknown():
    verdict = _verdict(expected="compaction", compaction_between=True,
                       after=_request("epoch:b", request_kind="compaction"))
    assert verdict["status"] == "unknown"
    assert verdict["causes"] == ["after-is-the-summary-ask"]


def test_a_compaction_whose_after_kind_is_unknown_cannot_be_judged():
    verdict = _verdict(expected="compaction", compaction_between=True,
                       after=_request("epoch:b", request_kind=None))
    assert verdict["status"] == "unknown"
    assert verdict["causes"] == ["after-kind-unknown"]


# ------------------------------------------------------------- P1-2: role comparisons
def _role_requests(epoch_a="epoch:r1", epoch_b="epoch:r2"):
    return [
        _request(epoch_a, chain="child:executor", role="executor",
                 session="session:cache-real--1", request_id="request:exec"),
        _request(epoch_b, chain="child:reviewer", role="reviewer",
                 session="session:cache-real--2", request_id="request:rev"),
    ]


def test_a_role_switch_compares_the_two_child_chains():
    verdict = probe.classify_role_switch(roles=["executor", "reviewer"],
                                         requests=_role_requests(), alignment=ALIGNED)
    assert verdict["status"] == "ok", verdict
    assert verdict["facts"]["rolesObserved"] == ["executor", "reviewer"]
    assert verdict["facts"]["epochSame"] is False


def test_two_roles_that_share_one_epoch_are_a_local_defect():
    verdict = probe.classify_role_switch(roles=["executor", "reviewer"],
                                         requests=_role_requests("epoch:same", "epoch:same"),
                                         alignment=ALIGNED)
    assert verdict["status"] == "local-identity-not-propagated"
    assert verdict["causes"] == ["two-roles-one-epoch"]


def test_a_role_switch_where_one_role_never_ran_is_not_exercised():
    verdict = probe.classify_role_switch(roles=["executor", "reviewer"],
                                         requests=_role_requests()[:1], alignment=ALIGNED)
    assert verdict["status"] == "not-exercised"
    assert verdict["causes"] == ["no-child-request-for-role:reviewer"]


def test_a_role_switch_whose_child_epoch_is_missing_is_unknown():
    requests = _role_requests()
    requests[1]["epochId"] = None
    verdict = probe.classify_role_switch(roles=["executor", "reviewer"], requests=requests,
                                         alignment=ALIGNED)
    assert verdict["status"] == "unknown"
    assert "insufficient-evidence:reviewer-epoch" in verdict["causes"]


def test_the_role_cell_reaches_the_role_comparison_through_classify_cell():
    """Review P1-2: the old selector looked for `chain == "child"` and could never match."""
    cell = {"cellId": "role-switch-r1", "scenario": "role-switch",
            "requires": ["fish-school"],
            "turns": [{"turn": 1, "role": "executor"},
                      {"turn": 2, "role": "reviewer",
                       "transition": {"expected": "identity-change", "changes": ["role"]}}]}
    evidence = {"requests": _role_requests(),
                "turns": [{"turn": 1, "exitCode": 0, "terminalState": "delivered"},
                          {"turn": 2, "exitCode": 0, "terminalState": "delivered"}],
                "compactions": [], "alignment": {"aligned": True, "pairedRequests": 2,
                                                 "turnWindows": 2, "ledgerRequests": 2,
                                                 "wireRequests": 2}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    transition = verdict["transitions"][0]
    assert transition["subject"] == "roles"
    assert transition["status"] == "ok", transition
    assert verdict["status"] == "ok", verdict


# ------------------------------------------------------- P1-5: cross-role concurrency
def _child(role, request_id, start, end, wire_n):
    return {"chain": f"child:{role}", "identity": {"roleId": role},
            "requestId": request_id, "receivedAt": start, "finishedAt": end,
            "wireN": wire_n, "turn": 1, "pairing": "paired", "epochId": f"epoch:{role}",
            "provider": {"reported": True, "cachedInputTokens": 0, "source": "tap"},
            "fingerprint": {"model": "gpt-6.2-sol", "toolsDigest": "sha256:t"}}


def test_requests_of_one_role_overlapping_is_not_two_roles_concurrent():
    children = [_child("executor", "r1", 1.0, 3.0, 1), _child("executor", "r2", 2.0, 4.0, 2),
                _child("reviewer", "r3", 10.0, 11.0, 3)]
    overlap = probe.cross_role_overlap(children)
    assert overlap["roleCount"] == 2
    assert overlap["overlapped"] is False
    assert overlap["sameRoleOverlapOnly"] is True


def test_requests_of_two_roles_overlapping_name_the_pair():
    children = [_child("executor", "r1", 1.0, 5.0, 1), _child("reviewer", "r2", 2.0, 3.0, 2)]
    overlap = probe.cross_role_overlap(children)
    assert overlap["overlapped"] is True
    assert overlap["pairs"][0]["roles"] == ["executor", "reviewer"]
    assert set(overlap["pairs"][0]["requestIds"]) == {"r1", "r2"}


def test_a_fish_cell_with_only_same_role_overlap_is_not_exercised():
    cell = {"cellId": "fish-r1", "scenario": "fish-school-concurrent",
            "requires": ["fish-school"], "turns": [{"turn": 1, "role": None}]}
    children = [_child("executor", "r1", 1.0, 3.0, 1), _child("executor", "r2", 2.0, 4.0, 2),
                _child("reviewer", "r3", 10.0, 11.0, 3)]
    evidence = {"requests": children, "turns": [{"turn": 1}], "compactions": [],
                "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert "not-exercised" in verdict["classes"]
    finding = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert finding["reasonKind"] == "roles-sequential"


def test_a_fish_cell_with_two_roles_in_flight_is_exercised():
    cell = {"cellId": "fish-r1", "scenario": "fish-school-concurrent",
            "requires": ["fish-school"], "turns": [{"turn": 1, "role": None}]}
    children = [_child("executor", "r1", 1.0, 5.0, 1), _child("reviewer", "r2", 2.0, 4.0, 2)]
    evidence = {"requests": children, "turns": [{"turn": 1}], "compactions": [],
                "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert "not-exercised" not in verdict["classes"]


# ------------------------------------------------- P1-4: the run really reached the target
def _turn(turn, model, host, role=None, transition=None):
    return {"turn": turn, "role": role, "transition": transition,
            "expectations": {"model": model, "endpointHost": host}}


def test_a_request_that_reached_another_model_is_an_invalid_run():
    cell = {"cellId": "c", "scenario": "model-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    request = _request("epoch:a", turn=1, model="deepseek-flash")
    request["upstreamHost"] = "www.poke2api.com"
    mismatches = probe.endpoint_mismatches(cell=cell, requests=[request])
    assert mismatches and mismatches[0]["what"] == "model"


def test_a_request_that_reached_another_endpoint_is_an_invalid_run():
    cell = {"cellId": "c", "scenario": "task-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    request = _request("epoch:a", turn=1)
    request["upstreamHost"] = "api.deepseek.com"
    mismatches = probe.endpoint_mismatches(cell=cell, requests=[request])
    assert mismatches and mismatches[0]["what"] == "endpointHost"


def test_a_successful_answer_without_a_recorded_upstream_is_an_invalid_run():
    cell = {"cellId": "c", "scenario": "task-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    request = _request("epoch:a", turn=1)
    request["upstreamHost"] = None
    request["status"] = 200
    mismatches = probe.endpoint_mismatches(cell=cell, requests=[request])
    assert mismatches and mismatches[0]["what"] == "endpointHost-missing"


def test_an_invalid_run_outranks_every_other_class():
    cell = {"cellId": "c", "scenario": "model-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    request = _request("epoch:a", turn=1, model="deepseek-flash")
    request["upstreamHost"] = "www.poke2api.com"
    evidence = {"requests": [request], "turns": [{"turn": 1}], "compactions": [],
                "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "invalid-run"
    assert probe.STATUS_ORDER.index("invalid-run") < probe.STATUS_ORDER.index("local-prefix-broken")


def test_a_model_switch_whose_wire_model_moved_is_ok_only_when_the_epoch_moved_too():
    cell = {"cellId": "c", "scenario": "model-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com"),
                      _turn(2, "deepseek-flash", "api.deepseek.com",
                            transition={"expected": "identity-change",
                                        "changes": ["model"]})]}
    before = _request("epoch:a", turn=1, model="gpt-6.2-sol")
    after = _request("epoch:b", turn=2, model="deepseek-flash", cached=0)
    for row, host in ((before, "www.poke2api.com"), (after, "api.deepseek.com")):
        row["upstreamHost"] = host
    evidence = {"requests": [before, after],
                "turns": [{"turn": 1, "exitCode": 0, "terminalState": "delivered"},
                          {"turn": 2, "exitCode": 0, "terminalState": "delivered"}],
                "compactions": [], "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["transitions"][0]["status"] == "ok"
    assert verdict["status"] == "ok"


# ----------------------------------------------------------------- infra and fake
def test_no_request_is_an_infra_failure_naming_the_exit_codes():
    cell = {"cellId": "c", "scenario": "task-switch", "turns": [{"turn": 1}]}
    evidence = {"requests": [],
                "turns": [{"turn": 1, "exitCode": 0, "terminalState": "delivered"}],
                "compactions": [], "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "infra-failure", verdict
    assert any(item["kind"] == "infra" for item in verdict["findings"])


def test_a_scripted_endpoint_is_never_evidence_but_still_classified():
    cell = {"cellId": "c", "scenario": "same-role-append",
            "turns": [_turn(1, "gpt-6.2-sol", "127.0.0.1:1"),
                      {**_turn(2, "gpt-6.2-sol", "127.0.0.1:1"),
                       "transition": {"expected": "append", "changes": []}}]}
    before = _request("epoch:a", turn=1)
    before["upstreamHost"] = "127.0.0.1:1"
    after = _request("epoch:a", turn=2, cached=0, extends=True)
    after["upstreamHost"] = "127.0.0.1:1"
    evidence = {"requests": [before, after],
                "turns": [{"turn": 1, "exitCode": 0}, {"turn": 2, "exitCode": 0}],
                "compactions": [], "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="fake")
    assert verdict["status"] == "not-evidence"
    assert verdict["wouldBeStatus"] == "provider-miss"
    assert verdict["transitions"], "a dry run must exercise the classifier"


# ------------------------------------------- P1-1: a turn that failed cannot make a cell ok
def _cell_turns(*states, exits=None):
    exits = exits or []
    turns = []
    for index, state in enumerate(states, start=1):
        turns.append({"turn": index, "turnId": f"turn:{index}", "startedAt": T0 + index,
                      "finishedAt": T0 + index + 0.5, "tapClosedAt": T0 + index + 1.0,
                      "exitCode": (exits[index - 1] if index - 1 < len(exits) else 0),
                      "terminalState": state})
    return turns


def _append_cell_evidence(states, exits=None):
    turns = _cell_turns(*states, exits=exits)
    cell = {"cellId": "same-role-append-r1", "scenario": "same-role-append",
            "repetition": 1,
            "turns": [{"turn": turn["turn"], "turnId": turn["turnId"],
                       "startedAt": turn["startedAt"], "finishedAt": turn["finishedAt"],
                       "tapClosedAt": turn["tapClosedAt"],
                       "expectations": {"model": "gpt-6.2-sol",
                                        "endpointHost": "www.poke2api.com"},
                       **({"transition": {"expected": "append", "changes": []}}
                          if turn["turn"] > 1 else {})}
                      for turn in turns]}
    ledger = [_ledger(index, 900 + 100 * index, request_id=f"request:{index}",
                      turn_id=f"turn:{index}")
              for index in range(1, len(turns) + 1)]
    bodies = []
    messages = [{"role": "user", "content": "0"}]
    for index in range(1, len(turns) + 1):
        if index > 1:
            messages = messages + [{"role": "assistant", "content": str(index)},
                                   {"role": "user", "content": str(index)}]
        bodies.append({"n": index, "method": "POST", "receivedAt": T0 + index + 0.1,
                       "finishedAt": T0 + index + 0.4, "status": 200,
                       "body": {"model": "gpt-6.2-sol", "messages": list(messages),
                                "tools": []},
                       "usage": {"prompt_tokens": 900 + 100 * index,
                                 "prompt_tokens_details": {"cached_tokens": 512}}})
    # `classify_cell` reads the plan (transitions, expectations) from the cell; the turn
    # *outcomes* come from the runner's factual rows, which are a different list.
    evidence = probe.build_cell_evidence(
        cell=cell, turns=turns, ledger_rows=ledger, wire_rows=bodies,
        compactions=[], projections=[], children=[])
    for row in evidence["requests"]:
        row["upstreamHost"] = "www.poke2api.com"
    return cell, evidence


def test_a_turn_that_exits_five_unverified_cannot_be_ok():
    """The live run's `same-role-append-r1`: three turns, exitCode 5, delivered_unverified,
    real cached tokens — and the cell was reported ok."""
    cell, evidence = _append_cell_evidence(("delivered_unverified",) * 3, exits=[5, 5, 5])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "task-failed", verdict
    assert verdict["turnGate"] == {"ok": False, "kind": "task-failed"}
    assert [item["ok"] for item in verdict["turnOutcomes"]] == [False, False, False]
    metrics = probe.cell_metrics(evidence)
    assert metrics["cachedInputTokens"] and metrics["providerCachedRatio"] is not None, (
        "the observable cache numbers are kept; only the pass is refused")


def test_a_turn_that_hits_its_budget_cannot_be_ok():
    """The live run's `role-switch-r1`: exitCode 3 / budget_exhausted, still `ok`."""
    cell, evidence = _append_cell_evidence(("budget_exhausted", "budget_exhausted"),
                                          exits=[3, 3])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "harness-failed", verdict
    assert any(item["kind"] == "turn-terminal" and item["owner"] == "harness-failed"
               for item in verdict["findings"])


def test_a_nonzero_exit_with_no_verdict_is_a_harness_failure():
    cell, evidence = _append_cell_evidence(("", ""), exits=[7, 0])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "harness-failed"


def test_an_unrecognised_terminal_state_is_unknown_and_never_ok():
    cell, evidence = _append_cell_evidence(("delivered", "something-new"), exits=[0, 0])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "unknown"
    assert verdict["turnGate"]["kind"] == "unknown"


def test_one_failed_turn_is_enough_to_stop_a_cell_passing():
    cell, evidence = _append_cell_evidence(("delivered", "delivered_unverified", "delivered"),
                                          exits=[0, 5, 0])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "task-failed"
    assert verdict["transitions"], "the transitions are still computed and reported"


def test_a_full_success_exit_zero_cell_is_still_ok():
    """The contrast case: same fixture, every turn `delivered` and exit 0."""
    cell, evidence = _append_cell_evidence(("delivered",) * 3, exits=[0, 0, 0])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "ok", verdict
    assert verdict["turnGate"] == {"ok": True, "kind": None}


def test_the_turn_gate_owner_precedence_is_harness_then_task_then_unknown():
    assert probe.turn_gate([{"exitCode": 3, "terminalState": "budget_exhausted"},
                            {"exitCode": 5, "terminalState": "delivered_unverified"}]
                           )["kind"] == "harness-failed"
    assert probe.turn_gate([{"exitCode": 5, "terminalState": "delivered_unverified"},
                            {"exitCode": 0, "terminalState": "whatever"}])["kind"] == (
        "task-failed")
    assert probe.turn_gate([{"exitCode": 0, "terminalState": "whatever"}])["kind"] == "unknown"


def test_a_failed_cell_is_not_a_usable_repetition_for_k():
    cells = [_cell("same-role-append", 1, "task-failed"),
             _cell("same-role-append", 2, "harness-failed"),
             _cell("same-role-append", 3, "ok")]
    row = probe.aggregate(cells)["scenarios"][0]
    assert row["usableCells"] == 1 and row["insufficientK"] is True


# ------------------------------------------- fish: mechanism failure vs model failure
def _fish_evidence(*, children, spawn_failures=()):
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 5.0, "exitCode": 0, "terminalState": "delivered"}]
    cell = {"cellId": "fish-school-concurrent-r1", "scenario": "fish-school-concurrent",
            "repetition": 1, "requires": ["fish-school"], "turns": [{"turn": 1, "role": None}]}
    # The parent's own request always exists — the model had to be called to attempt a spawn —
    # and it is what makes "no child" a fact about the spawn rather than about the endpoint.
    parent = _request("epoch:p", turn=1, request_kind="planner")
    evidence = {"requests": [parent] + list(children), "turns": turns, "compactions": [],
                "alignment": {"aligned": True},
                "toolFailures": list(spawn_failures)}
    return cell, evidence


def test_an_invalid_spawn_argument_is_a_task_failure_not_a_harness_one():
    """The live fish run: the model sent `task.spawn` without a non-empty `task`."""
    cell, evidence = _fish_evidence(
        children=[], spawn_failures=[{"errorClass": "invalid_input", "tools": ["task.spawn"],
                                      "summary": "`task` is the instruction the child works "
                                                 "on; it cannot be empty"}])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "task-failed", verdict
    report = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert report["reasonKind"] == "model-invalid-spawn"
    assert report["spawnFailures"][0]["errorClass"] == "invalid_input"
    assert "never entered" in report["why"]


def test_two_roles_with_store_intervals_that_overlap_are_exercised():
    """A child's requests never pair into the parent's tap window, so the concurrency question
    is answered from the store's child-turn intervals — the same basis `--fish-direct` uses."""
    # The real fish cells' children are unpaired: a child runs its own turn, so its rows have
    # no tap window. That is exactly the case the store basis exists for.
    cell, evidence = _fish_evidence(
        children=[_child("executor", "r1", None, None, None),
                  _child("reviewer", "r2", None, None, None)])
    evidence["childWindows"] = [
        {"role": "executor", "session": "s1", "start": "2026-11-23T05:03:41.113Z",
         "end": "2026-11-23T05:03:44.968Z"},
        {"role": "reviewer", "session": "s2", "start": "2026-11-23T05:03:42.000Z",
         "end": "2026-11-23T05:03:43.500Z"},
    ]
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    report = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert report["overlapBasis"] == "store-child-turns"
    assert report["storeOverlap"]["overlapped"] is True
    assert report["reasonKind"] is None, "the concurrency criterion held"
    assert "not-exercised" not in verdict["classes"]


def test_two_roles_whose_store_intervals_only_follow_one_another_are_sequential():
    cell, evidence = _fish_evidence(
        children=[_child("executor", "r1", T0 + 1, T0 + 2, 1),
                  _child("reviewer", "r2", T0 + 10, T0 + 11, 2)])
    evidence["childWindows"] = [
        {"role": "executor", "session": "s1", "start": "2026-11-23T05:03:41.113Z",
         "end": "2026-11-23T05:03:44.968Z"},
        {"role": "reviewer", "session": "s2", "start": "2026-11-23T05:03:45.984Z",
         "end": "2026-11-23T05:03:50.529Z"},
    ]
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    report = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert report["reasonKind"] == "roles-sequential"
    assert "followed one another" in report["why"]


def test_a_cell_with_no_paired_request_cannot_be_ok():
    """The concurrency precondition can hold while nothing about caching was measured: if no
    request is paired, no supplier number is attributed and the cell is `unknown`."""
    cell, evidence = _fish_evidence(
        children=[_child("executor", "r1", None, None, None),
                  _child("reviewer", "r2", None, None, None)])
    evidence["childWindows"] = [
        {"role": "executor", "session": "s1", "start": "2026-11-23T05:03:41.113Z",
         "end": "2026-11-23T05:03:44.968Z"},
        {"role": "reviewer", "session": "s2", "start": "2026-11-23T05:03:42.000Z",
         "end": "2026-11-23T05:03:43.500Z"},
    ]
    for row in evidence["requests"]:
        row["pairing"] = "unpaired"
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "unknown", verdict
    assert any(item["kind"] == "evidence-gap" for item in verdict["findings"])


def test_one_role_running_is_not_exercised_and_says_single_role():
    cell, evidence = _fish_evidence(
        children=[_child("executor", "r1", T0 + 1, T0 + 2, 1)])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "not-exercised"
    report = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert report["reasonKind"] == "single-role"


def test_two_roles_without_overlap_is_not_exercised_and_says_so():
    cell, evidence = _fish_evidence(
        children=[_child("executor", "r1", T0 + 1, T0 + 2, 1),
                  _child("reviewer", "r2", T0 + 10, T0 + 11, 2)])
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "not-exercised"
    report = next(item for item in verdict["findings"] if item["kind"] == "fish-school")
    assert report["reasonKind"] == "roles-sequential"


# ------------------------------------------------------------------------- k and sums
def _cell(scenario, repetition, status, *, ratio=0.5, declared_k=3, requests=2,
          reported=2, paired=None, ledger_rows=None):
    metrics = {"requests": requests, "pairedRequests": paired if paired is not None else requests,
               "unpairedRequests": (requests - (paired if paired is not None else requests)),
               "reportedRequests": reported,
               "unknownRequests": requests - reported,
               "providerCachedRatio": ratio, "usageCoverage": 1.0, "cacheCoverage": 1.0,
               "lostPrefixTokensEstimate": 0, "lostEstimatorVersion": probe.ESTIMATOR_VERSION,
               "prefixBreaks": [], "latencyMsMedian": 20.0, "turns": 1,
               "turnsNonZeroExit": 0, "reportedInputTokens": 1000, "cachedInputTokens": 500,
               "inputTokens": 1000, "outputTokens": 20}
    return {"cellId": f"{scenario}-r{repetition}", "scenario": scenario,
            "repetition": repetition, "declaredK": declared_k,
            "classification": {"status": status, "classes": [status]},
            "metrics": metrics,
            "ledgerRows": ledger_rows or [
                {"turn": 1, "requestId": "request:1", "source": "store",
                 "usage": {"inputTokens": 1000, "outputTokens": 10, "cachedInputTokens": 500,
                           "usageSource": "provider_reported"}},
                {"turn": 1, "requestId": "request:2", "source": "store",
                 "usage": {"inputTokens": 40, "outputTokens": 6, "cachedInputTokens": None,
                           "usageSource": "provider_reported"}}],
            "turns": [{"turn": 1, "exitCode": 0, "modelCalls": 2,
                       "requestUsage": [{"usage": {"inputTokens": 1000, "outputTokens": 10,
                                                   "source": "provider_reported",
                                                   "cachedInputTokens": 500}},
                                        {"usage": {"inputTokens": 0, "outputTokens": 0,
                                                   "source": "provider_reported",
                                                   "cachedInputTokens": None}}]}]}


def test_three_usable_cells_are_a_k3_comparison():
    cells = [_cell("task-switch", index, "ok", ratio=ratio)
             for index, ratio in ((1, 0.4), (2, 0.6), (3, 0.5))]
    summary = probe.aggregate(cells)
    row = summary["scenarios"][0]
    assert row["declaredK"] == 3 and row["usableCells"] == 3
    assert row["insufficientK"] is False
    assert row["providerCachedRatio"]["median"] == 0.5
    assert (row["providerCachedRatio"]["min"], row["providerCachedRatio"]["max"]) == (0.4, 0.6)


def test_two_usable_cells_are_reported_as_insufficient_k():
    cells = [_cell("task-switch", 1, "ok"), _cell("task-switch", 2, "not-exercised")]
    row = probe.aggregate(cells)["scenarios"][0]
    assert row["usableCells"] == 1
    assert row["insufficientK"] is True, "one usable cell is not a k=3 comparison"


def test_a_cell_without_a_reported_cache_field_enters_no_ratio():
    cells = [_cell("role-switch", 1, "unknown", ratio=None, reported=0)]
    row = probe.aggregate(cells)["scenarios"][0]
    assert row["providerCachedRatio"] is None
    assert row["unknownCacheRequests"] == 2, "unknown requests are counted, not zeroed"


def test_the_ratio_is_computed_over_paired_requests_only():
    evidence = {"requests": [_request("epoch:a", cached=500, pairing="paired"),
                             _request("epoch:b", cached=100, pairing="unpaired")],
                "turns": [{"turn": 1}], "compactions": [], "alignment": {"aligned": False}}
    metrics = probe.cell_metrics(evidence)
    assert metrics["pairedRequests"] == 1 and metrics["unpairedRequests"] == 1
    assert metrics["cachedInputTokens"] == 500, (
        "an unpaired request's supplier number is not evidence about anything")
    assert metrics["unknownRequests"] == 1


def test_the_ledger_is_the_per_request_ledger_deduped_by_request_id():
    duplicate = {"turn": 1, "requestId": "request:1", "source": "parent-summary",
                 "usage": {"inputTokens": 1000, "outputTokens": 10, "cachedInputTokens": 500,
                           "usageSource": "provider_reported"}}
    cell = _cell("task-switch", 1, "ok", ledger_rows=[
        {"turn": 1, "requestId": "request:1", "source": "store",
         "usage": {"inputTokens": 1000, "outputTokens": 10, "cachedInputTokens": 500,
                   "usageSource": "provider_reported"}},
        duplicate,
        {"turn": 1, "requestId": "request:2", "source": "store",
         "usage": {"inputTokens": 40, "outputTokens": 6, "cachedInputTokens": None,
                   "usageSource": "provider_reported"}},
        {"turn": 1, "requestId": "request:3", "source": "parent-summary",
         "usage": {"inputTokens": 400, "outputTokens": 9, "cachedInputTokens": None,
                   "usageSource": "provider_reported"}},
    ])
    book = probe.ledger([cell])
    assert book["totals"]["bookedRequests"] == 3, "one request id, one row"
    assert book["counts"]["duplicateRequestIds"] == 1
    assert book["totals"]["inputTokens"] == 1440
    assert book["totals"]["requestsWithUnknownCache"] == 2
    assert book["totals"]["meteringCoverage"] == 1.0
    assert book["counts"]["tapRequests"] == 2, (
        "the tap count is printed beside the ledger, not assumed equal")
    assert book["totals"]["cells"] == 1


def test_the_ledger_reports_metering_coverage_over_its_own_rows():
    cell = _cell("task-switch", 1, "ok", ledger_rows=[
        {"turn": 1, "requestId": "request:1", "source": "store",
         "usage": {"inputTokens": 10, "outputTokens": 1, "cachedInputTokens": 0,
                   "usageSource": "provider_reported"}},
        {"turn": 1, "requestId": "request:2", "source": "store",
         "usage": {"inputTokens": 10, "outputTokens": 1, "cachedInputTokens": None,
                   "usageSource": "provider_missing"}},
    ])
    totals = probe.ledger([cell])["totals"]
    assert totals["bookedRequests"] == 2 and totals["meteredRequests"] == 1
    assert totals["meteringCoverage"] == 0.5




# ============================================================ P1-R1: the tap's own drain
def _runner():
    import importlib

    return importlib.import_module("eval.lanes.real.run_cache_matrix")


def _tap_module():
    """The repository's real tap classes, imported the way the runner imports them."""
    import sys

    from eval import pool

    path = str(pool.LANES / "fx4" / "runners")
    if path not in sys.path:
        sys.path.insert(0, path)
    import tap_endpoint

    return tap_endpoint


class _SlowUpstream:
    """A loopback endpoint that answers after a delay, on this machine only.

    No network egress: the proxy is real, the upstream is a thread in this process, and the
    delay is what makes a request observably *in flight* so the drain has something to wait
    for.
    """

    def __init__(self, delay_seconds: float):
        import http.server
        import threading

        self.delay = delay_seconds
        delay = delay_seconds
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                received.append(self.path)
                if delay:
                    time.sleep(delay)
                body = (b'data: {"id":"x","choices":[{"index":0,"delta":{"content":"ok"},'
                        b'"finish_reason":"stop"}],"usage":{"prompt_tokens":900,'
                        b'"completion_tokens":5,"prompt_tokens_details":{"cached_tokens":0}}}'
                        b"\n\ndata: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.received = received
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _post(url: str, body: dict, *, timeout: float = 10.0) -> int:
    import urllib.error
    import urllib.request

    payload = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer local-test"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as error:  # a relayed 5xx is an answer, not a test failure
        error.read()
        return error.code


def _chat_body():
    return {"model": "gpt-6.2-sol",
            "messages": [{"role": "user", "content": "one"}], "stream": True}


def test_the_real_proxy_is_drained_by_waiting_for_its_row_to_finish(tmp_path):
    """P1-R1: `TapProxy` publishes no `wait_idle`; the drain reads the completion stamp."""
    module = _runner()
    upstream = _SlowUpstream(delay_seconds=0.3)
    tap = _tap_module().TapProxy(upstream.url, wire_path=tmp_path / "wire-1.jsonl")
    tap.start()
    try:
        import threading

        sender = threading.Thread(target=_post, args=(tap.base_url + "/chat/completions",
                                                      _chat_body()))
        sender.start()
        while not tap.rows:  # the request has to be in flight before the drain is asked
            time.sleep(0.01)
        drain = module.drain_tap(tap, timeout=5.0)
        sender.join(timeout=10)
    finally:
        upstream.stop()
        tap.stop()
    assert drain["method"] == "row-completion"
    assert drain["drained"] is True, drain
    assert drain["pending"] == 0
    assert drain["waitedMs"] >= 100, "the drain must actually wait for the in-flight request"
    assert not hasattr(tap, "wait_idle"), (
        "this test is about the class that has no wait_idle; if one is added, revisit it")
    assert tap.rows and "finishedAt" in tap.rows[0]


def test_a_request_that_finishes_during_the_drain_belongs_to_its_turn(tmp_path):
    module = _runner()
    upstream = _SlowUpstream(delay_seconds=0.25)
    tap = _tap_module().TapProxy(upstream.url, wire_path=tmp_path / "wire-1.jsonl")
    tap.start()
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": time.time() - 0.05,
              "finishedAt": time.time()}]
    try:
        import threading

        sender = threading.Thread(target=_post, args=(tap.base_url + "/chat/completions",
                                                      _chat_body()))
        sender.start()
        while not tap.rows:
            time.sleep(0.01)
        drain = module.drain_tap(tap, timeout=5.0)
        sender.join(timeout=10)
        turns[0]["tapClosedAt"] = time.time()
        turns[0]["tapDrain"] = drain
    finally:
        upstream.stop()
        tap.stop()
    wire_rows = module._read_wire_dir(tmp_path)
    assert len(wire_rows) == 1
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[_ledger(1, 900, turn_id="turn:1")], wire_rows=wire_rows,
        compactions=[], projections=[], children=[])
    assert evidence["alignment"]["unattributedWireRequests"] == 0
    assert evidence["requests"][0]["turn"] == 1
    assert evidence["requests"][0]["pairing"] == "paired", evidence["requests"][0]
    assert evidence["requests"][0]["latencyMs"] >= 100


def test_a_real_proxy_request_after_the_window_closed_is_unattributed(tmp_path):
    module = _runner()
    upstream = _SlowUpstream(delay_seconds=0.0)
    tap = _tap_module().TapProxy(upstream.url, wire_path=tmp_path / "wire-1.jsonl")
    tap.start()
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": time.time() - 0.05}]
    try:
        _post(tap.base_url + "/chat/completions", _chat_body())
        drain = module.drain_tap(tap, timeout=5.0)
        turns[0]["finishedAt"] = time.time()
        turns[0]["tapClosedAt"] = time.time()   # window closes here
        time.sleep(0.05)
        _post(tap.base_url + "/chat/completions", _chat_body())  # arrives after the window
        module.drain_tap(tap, timeout=5.0)
        turns[0]["tapDrain"] = drain
    finally:
        upstream.stop()
        tap.stop()
    wire_rows = module._read_wire_dir(tmp_path)
    assert len(wire_rows) == 2
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[_ledger(1, 900, turn_id="turn:1")], wire_rows=wire_rows,
        compactions=[], projections=[], children=[])
    assert evidence["alignment"]["wireRequests"] == 2
    assert evidence["alignment"]["unattributedWireRequests"] == 1, (
        "the request after the window is not attached to the turn")
    attached = [row for row in evidence["requests"] if row.get("wireN") is not None]
    assert len(attached) == 1 and attached[0]["turn"] == 1


def test_a_drain_that_times_out_is_an_infra_fact_naming_the_pending_request(tmp_path):
    module = _runner()
    upstream = _SlowUpstream(delay_seconds=2.0)
    tap = _tap_module().TapProxy(upstream.url, wire_path=tmp_path / "wire-1.jsonl")
    tap.start()
    try:
        import threading

        sender = threading.Thread(target=_post, args=(tap.base_url + "/chat/completions",
                                                      _chat_body()))
        sender.start()
        while not tap.rows:
            time.sleep(0.01)
        drain = module.drain_tap(tap, timeout=0.2)
        sender.join(timeout=10)
    finally:
        upstream.stop()
        tap.stop()
    assert drain["drained"] is False and drain["pending"] >= 1
    assert drain["pendingRows"], "a cut-off drain names the request it abandoned"
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": time.time() - 1.0,
              "finishedAt": time.time(), "tapClosedAt": time.time(),
              "tapDrained": False, "tapDrain": drain}]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[], wire_rows=module._read_wire_dir(tmp_path),
        compactions=[], projections=[], children=[])
    verdict = probe.classify_cell({"cellId": "c", "scenario": "task-switch",
                                   "repetition": 1, "turns": turns},
                                  evidence, endpoint_mode="proxy")
    assert verdict["status"] == "infra-failure"
    assert any(item["kind"] == "tap-drain" for item in verdict["findings"])


def test_a_real_proxy_with_no_upstream_still_records_and_drains(tmp_path):
    """A closed loopback port is the "no upstream" case: the proxy relays its own 502, the row
    still gets a completion stamp, and the drain therefore finishes instead of hanging."""
    module = _runner()
    tap = _tap_module().TapProxy("http://127.0.0.1:9/v1",
                                 wire_path=tmp_path / "wire-1.jsonl")
    tap.start()
    try:
        status = _post(tap.base_url + "/chat/completions", _chat_body())
        drain = module.drain_tap(tap, timeout=5.0)
    finally:
        tap.stop()
    assert status == 502, "the proxy relays the upstream failure instead of hiding it"
    assert drain["drained"] is True and drain["pending"] == 0
    rows = module._read_wire_dir(tmp_path)
    assert len(rows) == 1 and rows[0]["status"] == 502
    assert rows[0]["usage"] is None


def test_the_drain_uses_wait_idle_when_the_tap_publishes_one():
    """The other real class in this tree (`TapEndpoint`) does have the method; the drain has to
    prefer it instead of polling."""
    module = _runner()
    tap = _tap_module().TapEndpoint([{"text": "ok"}])
    tap.start()
    try:
        drain = module.drain_tap(tap, timeout=1.0)
    finally:
        tap.stop()
    assert drain["method"] == "wait_idle"
    assert drain["drained"] is True


# ==================================================== P1-R2: a 200 without a model is invalid
def _answered_row(model, host="www.poke2api.com", status=200):
    row = _request("epoch:a", turn=1, model=model)
    row["upstreamHost"] = host
    row["status"] = status
    if model is None:
        row["fingerprint"] = {"model": None, "toolsDigest": "sha256:t"}
    return row


def test_the_reached_host_is_the_turns_configured_upstream_not_the_wire_path():
    """The tap's `upstreamUrl` is the path it forwarded to (`/v1/chat/completions`), so a host
    derived from it is empty; the host is what the turn configured. First smoke caught this."""
    module = _runner()
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0, "tapUpstreamHost": "www.poke2api.com"}]
    wire = [dict(_wire(1, 900), upstreamUrl="/v1/chat/completions",
                 receivedAt=T0 + 0.2, finishedAt=T0 + 0.6, status=200)]
    evidence = probe.build_cell_evidence(
        cell={"cellId": "c", "scenario": "task-switch", "repetition": 1, "turns": turns},
        turns=turns, ledger_rows=[_ledger(1, 900, turn_id="turn:1")], wire_rows=wire,
        compactions=[], projections=[], children=[])
    row = evidence["requests"][0]
    assert row["upstreamPath"] == "/v1/chat/completions"
    assert row["upstreamHost"] == "www.poke2api.com", (
        "the host must come from the turn, not from a path")
    cell = {"cellId": "c", "scenario": "task-switch",
            "turns": [{**turns[0], "expectations": {"model": "gpt-6.2-sol",
                                                    "endpointHost": "www.poke2api.com"}}]}
    assert probe.endpoint_mismatches(cell=cell, requests=[row]) == []
    wrong = {**cell, "turns": [{**turns[0], "expectations": {
        "model": "gpt-6.2-sol", "endpointHost": "api.deepseek.com"}}]}
    mismatches = probe.endpoint_mismatches(cell=wrong, requests=[row])
    assert mismatches and mismatches[0]["what"] == "endpointHost"
    assert module is not None


def test_a_finalization_request_is_not_the_conversation_continuing():
    """A finalization answer carries no tool declarations, so its epoch is another domain by
    construction; comparing it to the next turn would invent an identity change (v3 live run)."""
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one"},
         {"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}],
        cached=512)
    # make turn 1 end with a finalization request on a different epoch
    last = evidence["requests"][0]
    finalization = dict(last)
    finalization.update({"n": 99, "requestKind": "finalization", "epochId": "epoch:final",
                         "requestId": "request:final", "pairing": "paired",
                         "chain": "parent", "turn": 1})
    evidence["requests"] = [evidence["requests"][0], finalization, evidence["requests"][1]]
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    transition = verdict["transitions"][0]
    assert transition["status"] == "ok", transition
    assert transition["facts"]["epochBefore"] == "epoch:a", (
        "the compared predecessor must be the last conversation request")


def test_a_retried_5xx_is_a_finding_not_a_failed_cell():
    cell, evidence = _paired_evidence(
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "one"},
         {"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}],
        cached=512)
    evidence["requests"].append({"n": 77, "turn": 2, "chain": "parent", "epochId": None,
                                 "requestId": "request:retry", "requestKind": "answer",
                                 "identity": {}, "provider": {"reported": False,
                                                              "cachedInputTokens": None,
                                                              "source": "none"},
                                 "usage": {}, "prefix": None, "fingerprint": None,
                                 "latencyMs": None, "pairing": "unpaired", "status": 502})
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] != "infra-failure", verdict
    assert any(item["kind"] == "upstream-retry" for item in verdict["findings"])


def test_a_cell_where_every_request_5xxed_is_still_infra():
    turns = [{"turn": 1, "turnId": "turn:1", "startedAt": T0, "finishedAt": T0 + 1.0,
              "tapClosedAt": T0 + 2.0, "exitCode": 0, "terminalState": "delivered"}]
    evidence = {"requests": [{"n": 1, "turn": 1, "chain": "parent", "epochId": None,
                              "requestId": None, "requestKind": None, "identity": {},
                              "provider": {"reported": False, "cachedInputTokens": None,
                                           "source": "none"},
                              "usage": {}, "prefix": None, "fingerprint": None,
                              "latencyMs": None, "pairing": "unpaired", "status": 502}],
                "turns": turns, "compactions": [], "alignment": {"aligned": False}}
    verdict = probe.classify_cell({"cellId": "c", "scenario": "task-switch", "repetition": 1,
                                   "turns": turns}, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "infra-failure"


def test_a_200_without_a_wire_model_is_an_invalid_run():
    cell = {"cellId": "c", "scenario": "model-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    mismatches = probe.endpoint_mismatches(cell=cell, requests=[_answered_row(None)])
    assert mismatches and mismatches[0]["what"] == "model-missing"


def test_a_200_without_a_wire_model_keeps_the_cell_out_of_the_conclusion():
    cell = {"cellId": "c", "scenario": "model-switch", "repetition": 1,
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    evidence = {"requests": [_answered_row(None)], "turns": [{"turn": 1}],
                "compactions": [], "alignment": {"aligned": True}}
    verdict = probe.classify_cell(cell, evidence, endpoint_mode="proxy")
    assert verdict["status"] == "invalid-run"


def test_a_200_with_the_declared_model_is_not_a_mismatch():
    cell = {"cellId": "c", "scenario": "task-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    assert probe.endpoint_mismatches(cell=cell, requests=[_answered_row("gpt-6.2-sol")]) == []


def test_a_failed_request_without_a_model_is_left_to_the_evidence_gate():
    """A 500 body that names no model is an infra fact, not a model-attribution mismatch."""
    cell = {"cellId": "c", "scenario": "task-switch",
            "turns": [_turn(1, "gpt-6.2-sol", "www.poke2api.com")]}
    assert probe.endpoint_mismatches(cell=cell,
                                     requests=[_answered_row(None, status=500)]) == []


def test_an_invalid_run_cell_is_not_a_usable_sample_for_k():
    cells = [_cell("model-switch", 1, "invalid-run"), _cell("model-switch", 2, "ok"),
             _cell("model-switch", 3, "ok")]
    row = probe.aggregate(cells)["scenarios"][0]
    assert row["usableCells"] == 2
    assert row["insufficientK"] is True, "an invalid run is not a repetition"


# ================================================ P1-R3: no-id rows are kept, real ids dedupe
def _summary_ledger_cell(*ids):
    turns = []
    for index, request_id in enumerate(ids, start=1):
        turns.append({"turn": index, "turnId": f"turn:{index}",
                      "requestUsage": [{"requestId": request_id, "recordedAt":
                                        f"2026-11-23T00:00:0{index}.000Z",
                                        "usage": {"inputTokens": 100 * index,
                                                  "outputTokens": 10,
                                                  "cachedInputTokens": None,
                                                  "source": "provider_reported"}}]})
    return {"cellId": "c", "scenario": "same-role-append", "repetition": 1, "turns": turns}


def test_two_summary_rows_without_an_id_are_both_kept():
    module = _runner()
    merged = module._merged_ledger(_summary_ledger_cell(None, None), [])
    assert len(merged) == 2, "a missing id must not be treated as one shared id"
    assert all(row["requestId"] is None and row["requestIdMissing"] for row in merged)


def test_an_empty_id_is_not_a_dedupe_key_either():
    module = _runner()
    merged = module._merged_ledger(_summary_ledger_cell("", None), [])
    assert len(merged) == 2


def test_a_genuinely_repeated_id_is_deduped_and_counted():
    module = _runner()
    merged = module._merged_ledger(_summary_ledger_cell("request:same", "request:same"), [])
    assert len(merged) == 1, "two rows claiming one id are one request"
    assert merged[0]["mergeDroppedDuplicateIds"] == 1, (
        "the guard counts what the merge dropped, not only what survived")
    book = probe.ledger([{**_summary_ledger_cell("request:same", "request:same"),
                          "metrics": {"requests": 2},
                          "classification": {"status": "ok", "classes": ["ok"]},
                          "counts": {"duplicateRequestIdsDropped":
                                     module._dropped_ids(merged)},
                          "ledgerRows": merged}])
    assert book["counts"]["duplicateRequestIds"] == 1
    assert book["totals"]["bookedRequests"] == 1


def test_the_ledger_counts_the_rows_whose_id_is_missing():
    cell = {**_summary_ledger_cell(None, None),
            "metrics": {"requests": 2}, "classification": {"status": "ok",
                                                          "classes": ["ok"]},
            "ledgerRows": _runner()._merged_ledger(_summary_ledger_cell(None, None), [])}
    book = probe.ledger([cell])
    assert book["totals"]["bookedRequests"] == 2
    assert book["totals"]["requestsWithMissingId"] == 2
    assert book["counts"]["requestsWithMissingId"] == 2
    assert book["totals"]["inputTokens"] == 300, "both rows are booked, not collapsed"


# --------------------------------- DS append scenario and the v3 request ceiling (result review)
def test_the_deepseek_append_scenario_exists_and_is_its_own_k3(matrix):
    """Review (result) §DS: three DS requests inside `model-switch` are not a DS append
    measurement. The matrix carries a fixed `deepseek-flash` append scenario of its own."""
    scenario = next(item for item in matrix["scenarios"] if item["id"] == "ds-same-role-append")
    assert scenario["endpointChangesPerTurn"] is False
    profiles = {turn.get("profileFile") or matrix["defaults"]["profileFile"]
                for turn in scenario["turns"]}
    assert profiles == {"ds-flash"}, "the DS scenario must not rely on the gpt profile"
    appends = [turn["transition"]["expected"] for turn in scenario["turns"][1:]]
    assert appends == ["append", "append"]
    assert matrix["k"] >= 3


def test_the_old_twenty_one_cells_are_not_shrunk_by_the_new_scenario(matrix):
    ids = {scenario["id"] for scenario in matrix["scenarios"]}
    for required in SEVEN:
        assert required in ids, f"{required} disappeared"
    assert "ds-same-role-append" in ids


def test_the_projected_ceiling_still_fits_the_hard_limit(matrix, tmp_path):
    plan = matrix_module.plan_document(matrix, out_root=tmp_path, label="dry",
                                       endpoint="proxy", binary="pet-harness.exe")
    cells = len(matrix["scenarios"]) * int(matrix["k"])
    turns = sum(len(scenario["turns"]) for scenario in matrix["scenarios"]) * int(matrix["k"])
    assert len(plan["cells"]) == cells
    assert plan["projected"]["turns"] == turns
    assert plan["projected"]["requestsCeiling"] == turns * (
        matrix["budgets"]["maxRequests"] + 1)
    assert plan["projected"]["withinCeiling"] is True
    assert plan["projected"]["requestsCeiling"] <= matrix["budgets"]["maxTotalRequests"]


# ------------------------------------- the harness mechanism, proven without a charged request
def _runner_module():
    import importlib

    return importlib.import_module("eval.lanes.real.run_cache_matrix")


def _direct_fish_binary():
    from eval import harness_identity

    path = harness_identity.binary_path()
    return path if path.is_file() else None


def test_a_two_role_direct_spawn_really_overlaps_in_the_store(tmp_path):
    """`--fish-direct`: a scripted endpoint emits two valid `task.spawn` calls; the children's
    store intervals must intersect, with two roles, two epochs and a usage row each.

    This is the harness mechanism, not the model: the matrix's own fish cell stays
    `task-failed`/`not-exercised` when a real model botches the spawn arguments.
    """
    import json
    import pathlib
    import subprocess
    import sys

    from eval import pool

    binary = _direct_fish_binary()
    if binary is None:
        import pytest

        pytest.skip("this tree has no built pet-harness, so the mechanism cannot be observed")
    module = _runner_module()
    completed = subprocess.run(
        [sys.executable, str(pool.EVAL_ROOT / "lanes" / "real" / "run_cache_matrix.py"),
         "--fish-direct", "--binary", str(binary), "--out", str(tmp_path), "--label", "direct"],
        cwd=str(pool.REPO_ROOT), capture_output=True, text=True, encoding="utf-8",
        timeout=600, check=False)
    assert completed.returncode == 0, (completed.stdout[-3000:], completed.stderr[-3000:])
    payload = json.loads((tmp_path / "direct" / "fish-direct" / "fish-direct.json").read_text(
        encoding="utf-8"))
    assert payload["mechanismOnly"] is True
    assert payload["endpointMode"] == "fake", "a direct fish test must not spend anything"
    assert payload["verdict"] == "mechanism-exercised", payload["checks"]
    assert payload["checks"] == {"twoRoles": True, "distinctEpochs": True,
                                 "overlapAcrossRoles": True, "usageForEachRole": True}
    assert sorted(payload["roles"]) == ["executor", "reviewer"]
    for role, entry in payload["roles"].items():
        assert entry["epochs"] and all(entry["epochs"]), role
        assert entry["requests"] >= 1
    epochs = {tuple(entry["epochs"]) for entry in payload["roles"].values()}
    assert len(epochs) == 2, "two roles must not share one epoch"
    overlap = payload["overlap"]["store"]
    assert overlap["overlapped"] is True and overlap["pairs"]
    pair = overlap["pairs"][0]
    assert pair["roles"][0] != pair["roles"][1]
    assert pair["start"] < pair["end"]
    assert payload["overlapBasis"].startswith("store child-turn intervals")
    cell = json.loads(pathlib.Path(payload["cellPath"]).read_text(encoding="utf-8"))
    assert cell["classification"]["status"] == "not-evidence", (
        "a scripted cell is never evidence about a provider")
    assert module is not None


# ------------------------------------------------------------------------ the schema
def _document(**overrides):
    request = {
        "n": 1, "turn": 1, "chain": "parent", "epochId": "epoch:a",
        "identity": {}, "provider": {"reported": True, "cachedInputTokens": 0},
        "prefix": {"extends": True, "estimatorVersion": probe.ESTIMATOR_VERSION},
        "fingerprint": {"combinedDigest": "sha256:" + "0" * 64},
        "latencyMs": 12.0, "usage": {"inputTokens": 900},
    }
    request.update(overrides.pop("request", {}))
    document = {
        "cellId": "task-switch-r1", "scenario": "task-switch", "repetition": 1,
        "endpointMode": "proxy", "binary": {"harnessSha256": "sha256:" + "1" * 64},
        "classification": {"status": "ok", "classes": ["ok"], "transitions": [],
                           "findings": []},
        "metrics": {"requests": 1, "reportedRequests": 1, "unknownRequests": 0,
                    "usageCoverage": 1.0, "cacheCoverage": 1.0, "providerCachedRatio": 0.0,
                    "lostPrefixTokensEstimate": 0,
                    "lostEstimatorVersion": probe.ESTIMATOR_VERSION},
        "turns": [], "requests": [request], "evidence": {"alignment": {"aligned": True}},
        "generatedAt": "2026-11-23T00:00:00",
    }
    document.update(overrides)
    return document


def test_a_complete_cell_document_validates():
    assert probe.validate_cell(_document()) == []


def test_an_unreported_cache_may_not_carry_a_value():
    document = _document(request={"provider": {"reported": False, "cachedInputTokens": 0}})
    problems = probe.validate_cell(document)
    assert any("an unreported cache cannot carry a value" in problem for problem in problems)


def test_an_estimate_without_its_estimator_version_is_refused():
    document = _document(request={"prefix": {"extends": True}})
    problems = probe.validate_cell(document)
    assert any("estimator version" in problem for problem in problems)


def test_a_ledger_that_metered_more_than_it_booked_is_refused():
    problems = probe.validate_ledger({"totals": {"cells": 1, "bookedRequests": 1,
                                                 "meteredRequests": 2, "inputTokens": 0,
                                                 "outputTokens": 0, "cachedInputTokens": 0}})
    assert any("more requests were metered than booked" in problem for problem in problems)
