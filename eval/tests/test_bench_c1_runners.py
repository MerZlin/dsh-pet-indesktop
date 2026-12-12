"""C1 runners: the matrix that runs, the roles that get billed, and the route each cell takes.

Astra's review of C0 found three things this file exists to prevent from recurring:

* the BFCL C1 "commands" named one category while the manifest promised six, and nothing
  bound the 18 frozen entry ids to what would actually be generated;
* τ²'s C1 task was a placeholder (`<frozen id>`) and its simulator was the arm's own model
  with no record of which budget pool paid for it;
* a promise that each cell states its route, because route (a) measures a model under
  BFCL's harness and route (b) would measure ours — different claims, same word "BFCL".

The tests below are offline: they read the shipped manifests, build the matrices in memory,
and check the commands they would emit. One test asserts the *absence* of the official
package degrades to exit 2 rather than a green plan, because a binding check that quietly
passes when nothing was checked is the failure mode that matters.
"""
from __future__ import annotations

import importlib.util
import json

import pytest

from eval import pool
from eval.tools import bench_ledger as ledger_module

LANES = pool.EVAL_ROOT / "lanes"


def load_module(name: str, relative: str):
    """The lane scripts are loaded by path: `eval/lanes/` is not a package."""
    path = LANES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bfcl():
    return load_module("bfcl_run_c1", "bfcl/run_c1.py")


@pytest.fixture(scope="module")
def tau2():
    return load_module("tau2_run_c1", "tau2/run_c1.py")


def read_json(*parts):
    return json.loads((LANES.joinpath(*parts)).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ BFCL: the matrix
def test_the_bfcl_matrix_is_the_declared_frame_and_every_cell_names_a_route(bfcl):
    manifest = read_json("bfcl", "bench.json")
    resolved = read_json("bfcl", "resolved-ids.json")
    matrix = bfcl.matrix(manifest, resolved)

    assert len(matrix) == 36, "6 categories x 3 entries x 2 models"
    assert len({cell["cellId"] for cell in matrix}) == 36, "cell ids must be unique"
    for cell in matrix:
        assert cell["route"] in bfcl.ROUTES, cell
        assert cell["entryId"], cell
        assert cell["entryId"] in cell["entryIds"], cell
        assert cell["model"] in manifest["c1"]["models"], cell
    assert {(cell["category"], cell["model"]) for cell in matrix} == {
        (category, model)
        for category in manifest["c1"]["categories"]
        for model in manifest["c1"]["models"]
    }, "every category x model pair must be present"


def test_the_bfcl_matrix_covers_all_six_categories_not_just_the_simplest(bfcl):
    """The C0 defect was a command for `simple_python` standing in for six categories."""
    manifest = read_json("bfcl", "bench.json")
    resolved = read_json("bfcl", "resolved-ids.json")
    matrix = bfcl.matrix(manifest, resolved)
    assert {cell["category"] for cell in matrix} == set(manifest["c1"]["categories"])
    assert len({cell["category"] for cell in matrix}) == 6
    commands = bfcl.commands(manifest, resolved)
    covered = {category for command in commands for category in command["categories"]}
    assert covered == set(manifest["c1"]["categories"]), (
        f"the emitted commands cover {sorted(covered)}; a command set that skips a "
        "category is the C0 defect again")


def test_the_bfcl_id_file_binds_exactly_the_frozen_entries(bfcl):
    """One category key per category, carrying the 18 scored ids plus any prerequisites.

    The file has to mix scored entries and prerequisites under one key (that is the shape the
    loader expands), so the two halves are separated by `selections()` and only the scored
    half is ever a denominator.
    """
    resolved = read_json("bfcl", "resolved-ids.json")
    payload = bfcl.id_file_payload(resolved)
    halves = bfcl.selections(resolved)
    scored, prerequisites = halves["scored"], halves["prerequisites"]

    assert len(scored) == 18 and len(set(scored)) == 18
    frozen = {entry for category in resolved["categories"] for entry in category["entryIds"]}
    assert set(scored) == frozen, "the id file must be the frozen list, not a re-derivation"
    assert len(prerequisites) == 10, "memory_kv's customer prerequisites"
    assert not set(scored) & set(prerequisites)

    for category in resolved["categories"]:
        ids = payload[category["category"]]
        assert set(category["entryIds"]) <= set(ids), category["category"]
        assert len(ids) == len(category["entryIds"]) + len(category.get("prerequisiteIds") or [])


def test_memory_prerequisites_are_declared_because_they_are_billed(bfcl):
    """A memory cell without its prerequisite conversations has no memory to read."""
    resolved = read_json("bfcl", "resolved-ids.json")
    memory = [category for category in resolved["categories"]
              if category["category"] == "memory_kv"][0]
    assert memory["entryIds"], memory
    assert memory.get("prerequisiteIds"), (
        "memory_kv entries depend on prerequisite conversations; listing the three scored "
        "ids alone leaves depends_on pointing at entries that are never generated")
    payload = bfcl.id_file_payload(resolved)
    assert set(memory["prerequisiteIds"]) <= set(payload["memory_kv"]), (
        "the prerequisites must travel in the same category key the loader reads")


def test_the_bfcl_plan_states_that_route_a_is_a_model_profile(bfcl):
    manifest = read_json("bfcl", "bench.json")
    resolved = read_json("bfcl", "resolved-ids.json")
    plan = bfcl.plan(manifest, resolved)
    assert plan["route"] == "a-official-generate"
    assert plan["claim"] == "model-profile-under-official-bfcl-harness"
    assert "harness" not in plan["claim"] or "official" in plan["claim"], plan["claim"]
    assert plan["cells"] == 36
    # route (b) moved from "blocked" to "implemented in prompting mode": the adapter exists and
    # must say which mode it runs, because a prompting profile must never be quoted as FC.
    assert plan["routeB"]["status"] == "implemented-prompting-only", plan["routeB"]
    assert plan["routeB"]["implemented"]["mode"] == "prompting", (
        "the harness route is a prompting route; claiming FC would misdescribe both sides")
    assert plan["routeB"]["remaining"], (
        "an implemented-but-partial route must still name what is missing (FC kernel interface, "
        "paid pairing)")


def test_route_b_reports_what_it_is_and_what_it_is_not(bfcl):
    """Implemented, in prompting mode, with the FC gap and the unpaid pairing still named."""
    status = bfcl.route_b_status(read_json("bfcl", "bench.json"))
    assert status["status"] == "implemented-prompting-only"
    assert status["requires"], "the FC kernel interface requirement must stay named"
    assert status["what"] and status["why"]


def test_a_binding_check_without_the_official_package_is_exit_two(bfcl, capsys):
    """The bench venv has no bfcl installed: the check must refuse, not report success."""
    code = bfcl.main(["--verify-binding", "--project-root", str(pool.EVAL_ROOT)])
    assert code == 2, capsys.readouterr().out


def test_the_bfcl_plan_writes_the_id_file_where_the_loader_reads_it(bfcl, tmp_path):
    resolved = read_json("bfcl", "resolved-ids.json")
    written = bfcl.write_id_file(tmp_path, resolved)
    assert written.name == "test_case_ids_to_generate.json"
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert set(payload) >= {category["category"] for category in resolved["categories"]}


# ------------------------------------------------------------------- τ²: the two arms
def test_the_tau2_task_is_a_literal_id_with_a_digest_not_a_placeholder(tau2):
    manifest = read_json("tau2", "bench.json")
    frozen = manifest["c1"]["frozenTask"]
    assert frozen["taskId"] == "0"
    assert "<" not in frozen["taskId"] and "frozen" not in frozen["taskId"]
    assert frozen["subsetSha256"] == manifest["official"]["data"]["taskSubsets"]["airline"]["sha256"]
    assert len(frozen["taskDocumentSha256"]) == 64
    assert frozen["digestAlgorithm"], "a digest with no stated algorithm is a number, not a pin"
    assert frozen["sourceRevision"] == "regional-release-data-v16"


def test_every_tau2_role_names_a_model_and_a_declared_pool(tau2):
    manifest = read_json("tau2", "bench.json")
    roles = tau2.roles(manifest)
    assert set(roles) == {"agent", "simulator", "judge"}
    for name, role in roles.items():
        assert role["model"], name
        assert role["pool"] in manifest["budgets"], (name, role["pool"])
        assert role["flag"], name
    assert roles["agent"]["model"] == manifest["c1"]["models"]["agentBaseline"], (
        "the agent role's model comes from the pinned arms, not from a default")


def test_the_simulator_sharing_the_agent_model_is_still_a_separate_ledger_role(tau2):
    """Same key, same pool, different role: the spend must not disappear into the agent's."""
    manifest = read_json("tau2", "bench.json")
    plan = tau2.plan(manifest)
    shared = plan["sharedKeyRoles"]
    assert shared, "the manifest must state when two roles run on one credential"
    for item in shared:
        assert item["pool"] in manifest["budgets"]
        assert item["roles"] and set(item["roles"]) <= {"agent", "simulator", "judge"}
        assert item["capNote"], "a shared key must name the cap its roles merge under"
    for arm in plan["arms"]:
        assert arm["ledgerRoles"] == ["agent", "simulator", "judge"]
        assert arm["agentPool"] in manifest["budgets"]
        assert arm["simulatorPool"] in manifest["budgets"]
        assert arm["judgePool"] in manifest["budgets"]


def test_the_tau2_commands_pin_all_three_role_flags(tau2):
    manifest = read_json("tau2", "bench.json")
    plan = tau2.plan(manifest)
    assert len(plan["arms"]) == 2
    for arm in plan["arms"]:
        command = " ".join(arm["command"])
        assert "--agent-llm" in command
        assert "--user-llm" in command
        assert "--communicate-judge" in command, (
            "the semantic communicate judge is billed on every run; leaving it at its "
            "default spends on a model no ceiling covers")
        assert "--task-ids 0" in command or "--task-ids" in arm["command"]
        assert "--dry-run" in arm["command"], "the emitted command must be the dry run"


def test_the_tau2_judge_defaults_that_are_outside_the_pools_are_named(tau2):
    """τ²'s shipped defaults are models no declared ceiling covers; C1 must say so."""
    manifest = read_json("tau2", "bench.json")
    overrides = manifest["c1"]["roleOverrides"]
    # The defaults were verified in a --dry-run resolved config at C0, not assumed:
    # src/tau2/config.py DEFAULT_LLM_USER and DEFAULT_SEMANTIC_COMMUNICATE_MODEL.
    assert overrides["judge"]["replacesDefault"] == "gpt-5.5"
    assert overrides["simulator"]["replacesDefault"] == "gpt-4.1-2025-04-14"
    assert manifest["c1"]["notBilled"]["autoReview"] is False, (
        "the review model defaults outside both pools; C1 must leave --auto-review off")


# ------------------------------------------------------------ the plan/check contract
def test_both_runners_plan_without_spending(bfcl, tau2, capsys):
    manifest_bfcl = read_json("bfcl", "bench.json")
    resolved = read_json("bfcl", "resolved-ids.json")
    assert bfcl.main(["--plan", "--json"]) == 0
    assert tau2.main(["--plan", "--json"]) == 0
    out = capsys.readouterr().out
    assert "36" in out and "2" in out


def test_the_lane_declarations_agree_with_the_ledger_frame(bfcl, tau2):
    """The runner's cell count and the ledger's denominator are the same promise."""
    for lane, module in (("bfcl", bfcl), ("tau2", tau2)):
        manifest = read_json(lane, "bench.json")
        ledger = ledger_module.Ledger(manifest)
        planned = ledger.frame["plannedCells"]
        if lane == "bfcl":
            assert len(module.matrix(manifest, read_json(lane, "resolved-ids.json"))) == planned
        else:
            assert module.plan(manifest)["cells"] == planned


def test_the_tau2_agent_flag_carries_a_routing_string_not_the_pool_id(tau2):
    """Caught by executing the emitted command: `--agent-llm ds/deepseek-flash` is not a
    model any provider knows. The id carries the pool; a separate string routes the call."""
    manifest = read_json("tau2", "bench.json")
    routing = manifest["c1"]["tau2Models"]
    for arm in tau2.plan(manifest)["arms"]:
        index = arm["command"].index("--agent-llm")
        value = arm["command"][index + 1]
        assert value == routing[arm["agentModel"]], (value, arm["agentModel"])
        assert value != arm["agentModel"], "the pool id and the routing string are not the same"


def test_the_tau2_judge_argument_is_one_json_argv_element(tau2):
    """`--communicate-judge` takes JSON; split across argv it silently becomes a bad flag."""
    manifest = read_json("tau2", "bench.json")
    for arm in tau2.plan(manifest)["arms"]:
        index = arm["command"].index("--communicate-judge")
        payload = json.loads(arm["command"][index + 1])
        assert payload["model"] == manifest["c1"]["tau2Models"][arm["judgeModel"]]


# ------------------------------------- BFCL: the DS credential reaches the OpenAI handler
def _execute_module():
    return load_module("bfcl_execute_c1", "bfcl/execute_c1.py")


def test_the_ds_credential_is_renamed_in_the_child_and_nowhere_else():
    """BFCL's handler reads OPENAI_API_KEY; the DS provider names its key DEEPSEEK_API_KEY.

    The rename happens on a dict inside the child process. The parent's environment, argv and
    every file stay untouched — a key that reaches a log or a command line is a key in git.
    """
    module = _execute_module()
    sentinel = "sk-sentinel-not-a-real-key-0000"
    child = {"DEEPSEEK_API_KEY": sentinel, "DEEPSEEK_API_BASE": "https://api.deepseek.com/v1"}
    mapping = module.map_child_environment("ds/deepseek-flash", child)

    assert mapping == {"credentialVar": "OPENAI_API_KEY", "credentialPresent": True,
                       "baseVar": "OPENAI_BASE_URL", "basePresent": True}
    assert child["OPENAI_API_KEY"] == sentinel
    assert child["OPENAI_BASE_URL"] == "https://api.deepseek.com/v1"
    assert "DEEPSEEK_API_KEY" not in child, "the source name must not linger beside the alias"
    assert sentinel not in json.dumps(mapping), "the mapping report carries names, never values"
    assert sentinel not in repr(mapping)


def test_the_mapping_fails_closed_without_a_credential():
    module = _execute_module()
    with pytest.raises(module.CredentialMapError):
        module.map_child_environment("ds/deepseek-flash", {})
    with pytest.raises(module.CredentialMapError):
        module.map_child_environment("some/unknown-model", {"OPENAI_API_KEY": "x"})


def test_the_gpt_provider_needs_no_rename():
    module = _execute_module()
    env = {"OPENAI_API_KEY": "sk-sentinel", "OPENAI_BASE_URL": "https://www.poke2api.com/v1"}
    mapping = module.map_child_environment("gpt-6.2-sol", env)
    assert mapping["credentialVar"] == "OPENAI_API_KEY" and env["OPENAI_API_KEY"] == "sk-sentinel"


def test_the_registered_handler_reads_the_mapped_names():
    """The alias is only useful if BFCL's handler is the thing that consumes it."""
    module = _execute_module()
    readme = (LANES / "bfcl" / "execute_c1.py").read_text(encoding="utf-8")
    assert "OpenAICompletionsHandler" in readme
    assert module.ALIASES["ds/deepseek-flash"]["to"] == "OPENAI_API_KEY"
