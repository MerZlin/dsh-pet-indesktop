"""The three-role ledger: what it refuses, and why each refusal is a number saved.

A public benchmark result is four claims travelling together — a frame, a score over that
frame, a bill split by role, and a failure classification. Each test below asserts one of
them against a value a run could plausibly produce, because every one of these has a
comfortable-looking wrong version:

* a denominator recomputed from what finished (30/30 instead of 30/36);
* a bill that counts the agent and forgets the simulator and the judge, which are calls on
  the same account;
* an infrastructure failure counted as a task failure, or quietly dropped;
* a ceiling treated as a target, or raised to fit a run that already happened.

The ledger's job is to make the wrong version impossible to write down, so the tests are
written as "this call is refused" rather than "this number is computed".
"""
from __future__ import annotations

import json

import pytest

from eval.tools import bench_ledger as ledger_module

LANES = ledger_module.REPO_ROOT / "eval" / "lanes"


def a_manifest(**overrides) -> dict:
    """A small lane that promises 6 cells and may spend 1,000 tokens of DS."""
    manifest = {
        "laneId": "planted",
        "status": "ready",
        "scoreKind": "requested-scope",
        "budgets": {"ds": 1000, "gpt-sol": 500},
        "c1": {"plannedCells": 6, "arms": 2, "trials": 1,
               "denominatorNote": "3 tasks x 2 arms x 1 trial = 6 cells"},
    }
    manifest.update(overrides)
    return manifest


def a_call(cell="cell-0", role="agent", pool="ds", status="scored", **overrides) -> dict:
    entry = {"cell": cell, "role": role, "pool": pool, "status": status,
             "tokens": {"input": 10, "output": 5, "cached": 0}}
    entry.update(overrides)
    return entry


# ------------------------------------------------------------------ the three roles
def test_the_simulator_and_the_judge_are_counted_apart_from_the_agent():
    """One cell, three calls: the agent's 15 tokens are a third of what the cell cost."""
    ledger = ledger_module.Ledger(a_manifest())
    ledger.charge(a_call(role="agent"))
    ledger.charge(a_call(role="simulator", tokens={"input": 20, "output": 10, "cached": 4}))
    ledger.charge(a_call(role="judge", tokens={"input": 7, "output": 3}))

    roles = ledger.report()["tokens"]["byPoolRole"]["ds"]
    assert roles["agent"] == {"calls": 1, "tokens": 15, "cached": 0}
    assert roles["simulator"] == {"calls": 1, "tokens": 30, "cached": 4}
    assert roles["judge"] == {"calls": 1, "tokens": 10, "cached": 0}
    assert ledger.spent()["ds"] == 55, "the pool total is the sum of every role"


def test_a_call_that_belongs_to_no_role_is_refused():
    ledger = ledger_module.Ledger(a_manifest())
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger.charge(a_call(role="grader"))
    assert "no role" in str(error.value) or "not one of" in str(error.value)


def test_a_cache_hit_cannot_exceed_the_prompt_it_hit():
    """`cached` is a subset of `input`; counting it as extra spend double-bills the cell."""
    ledger = ledger_module.Ledger(a_manifest())
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger.charge(a_call(tokens={"input": 5, "output": 1, "cached": 9}))
    assert "subset" in str(error.value)


# ---------------------------------------------- what a token count may and may not be
def test_a_negative_component_is_refused_even_when_the_total_looks_positive():
    """input -5 / output 10 is 5 tokens: a negative component is how spend disappears."""
    ledger = ledger_module.Ledger(a_manifest())
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger.charge(a_call(tokens={"input": -5, "output": 10, "cached": 0}))
    assert "negative" in str(error.value)
    assert ledger.spent()["ds"] == 0, "a refused entry must not have been charged"


@pytest.mark.parametrize("field", ("input", "output", "cached"))
@pytest.mark.parametrize("value", (-1, -1000, 1.5, 0.0, "12", True, False, None, [1]))
def test_every_token_field_rejects_anything_but_a_nonnegative_integer(field, value):
    """Floats, strings, bools and negatives are refused by name, not silently coerced."""
    ledger = ledger_module.Ledger(a_manifest())
    tokens = {"input": 5, "output": 2, "cached": 0}
    tokens[field] = value
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger.charge(a_call(tokens=tokens))
    assert field in str(error.value), str(error.value)


def test_a_negative_cached_cannot_credit_the_prompt_back():
    """cached -5 must not make a 10-token prompt look like 5 tokens of work."""
    ledger = ledger_module.Ledger(a_manifest())
    with pytest.raises(ledger_module.LedgerError):
        ledger.charge(a_call(tokens={"input": 10, "output": 0, "cached": -5}))


def test_zero_tokens_on_every_field_is_legal():
    """A blocked or empty call is a real event; it is not a validation failure."""
    ledger = ledger_module.Ledger(a_manifest())
    ledger.charge(a_call(tokens={"input": 0, "output": 0, "cached": 0}))
    ledger.charge({"cell": "c-1", "role": "judge", "pool": "ds", "status": "blocked"})
    assert ledger.spent()["ds"] == 0
    assert ledger.report()["tokens"]["byPoolRole"]["ds"]["agent"]["calls"] == 1


def test_an_absurd_count_is_accepted_by_the_type_and_refused_by_the_ceiling():
    """A big number is not a malformed one: the ceiling is what stops it."""
    ledger = ledger_module.Ledger(a_manifest(budgets={"ds": 1000}))
    with pytest.raises(ledger_module.BudgetRefused) as error:
        ledger.charge(a_call(tokens={"input": 10 ** 12, "output": 0}))
    assert "ceiling" in str(error.value)


def test_a_token_count_cannot_be_smuggled_in_as_a_float_string_via_an_int_conversion():
    """`int(True)` is 1 and `int('12')` is 12; neither is a measurement."""
    ledger = ledger_module.Ledger(a_manifest())
    for tokens in ({"input": True, "output": 0}, {"input": "12", "output": 0},
                   {"input": 1.0, "output": 0}):
        with pytest.raises(ledger_module.LedgerError):
            ledger.charge(a_call(tokens=tokens))


# ------------------------------------------------------------------- the two ceilings
def test_the_ds_ceiling_is_a_hard_cap_and_is_enforced_before_the_spend():
    manifest = a_manifest(budgets={"ds": 100})
    ledger = ledger_module.Ledger(manifest)
    ledger.charge(a_call(tokens={"input": 90, "output": 10}))  # exactly at the ceiling
    assert ledger.headroom()["ds"] == 0
    with pytest.raises(ledger_module.BudgetRefused) as error:
        ledger.charge(a_call(cell="cell-1", tokens={"input": 1, "output": 0}))
    assert "upper bound" in str(error.value)
    assert ledger.report()["budgetExhausted"]["ds"] is True


def test_a_lane_may_not_declare_more_than_the_user_s_hard_caps():
    """DS is 500M and GPT 6.2/6.1 sol 100M combined; a manifest above that is refused."""
    over = a_manifest(budgets={"ds": ledger_module.HARD_CAPS["ds"] + 1})
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger_module.Ledger(over)
    assert "above the hard cap" in str(error.value)

    invented = a_manifest(budgets={"some-other-provider": 10})
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger_module.Ledger(invented)
    assert "no hard cap" in str(error.value)


def test_the_caps_are_the_numbers_the_user_set():
    """Pinned here so a quieter edit to the module cannot loosen the budget."""
    assert ledger_module.HARD_CAPS == {"ds": 500_000_000, "gpt-sol": 100_000_000}
    assert ledger_module.INFRA_HALT_SHARE == 0.10


def test_an_unspent_budget_is_not_a_problem():
    """The budget is a ceiling, not a target: a ledger with no entries is valid and quiet."""
    report = ledger_module.Ledger(a_manifest()).report()
    assert report["tokens"]["budgetIsCeiling"] is True
    assert report["tokens"]["spent"] == {"ds": 0, "gpt-sol": 0}
    assert report["budgetExhausted"] == {"ds": False, "gpt-sol": False}
    assert report["denominator"]["attempted"] == 0


# ---------------------------------------------------------------- the denominator
def test_the_score_divides_by_what_was_promised_not_by_what_finished():
    """Four of six cells passed and two never ran: the quotable number is 4/6, not 4/4."""
    ledger = ledger_module.Ledger(a_manifest())
    for index in range(4):
        ledger.charge(a_call(cell=f"cell-{index}"))
    tally = ledger.report()["denominator"]
    assert (tally["passed"], tally["planned"], tally["scored"]) == (4, 6, 4)
    assert tally["score"]["overPlanned"] == pytest.approx(4 / 6)
    assert tally["score"]["observed"] == pytest.approx(1.0)
    assert tally["score"]["quoted"] == "overPlanned", (
        "the honest number is the one that counts the cells that did not run")
    assert tally["notAttempted"] == 2
    assert any("never attempted" in note for note in ledger.report()["review"]["notes"])


def test_a_frame_redefined_after_the_run_is_refused():
    """Seven attributed cells against a frame of six means the manifest was edited, not run."""
    ledger = ledger_module.Ledger(a_manifest(), entries=[a_call(cell=f"c-{i}") for i in range(7)])
    with pytest.raises(ledger_module.DenominatorShrunk):
        ledger_module.check(a_manifest(), {"entries": ledger.entries})


def test_a_manifest_without_a_frame_is_refused():
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger_module.Ledger(a_manifest(c1={"denominatorNote": "two calls"}))
    assert "plannedCells" in str(error.value)

    with pytest.raises(ledger_module.LedgerError) as error:
        ledger_module.Ledger(a_manifest(c1={"plannedCells": 6}))
    assert "denominatorNote" in str(error.value), (
        "a bare number is a label; the note is what makes it a frame")


# --------------------------------------------------------- infrastructure vs task
def test_an_infrastructure_failure_is_not_a_task_failure():
    ledger = ledger_module.Ledger(a_manifest())
    ledger.charge(a_call(cell="c-0"))
    ledger.charge(a_call(cell="c-1", status="task-failed"))
    ledger.charge(a_call(cell="c-2", status="infra-failed"))
    tally = ledger.report()["denominator"]
    assert (tally["passed"], tally["taskFailed"], tally["infraFailed"]) == (1, 1, 1)
    assert tally["score"]["overPlanned"] == pytest.approx(1 / 6), (
        "an infrastructure failure is neither a pass nor a task failure; it is a cell "
        "without a verdict, so it leaves the numerator alone")
    notes = " ".join(ledger.report()["review"]["notes"])
    assert "infrastructure failure" in notes and "excluded from task failures" in notes


def test_infrastructure_failures_past_the_share_stop_the_batch():
    """Two of six cells is 33%: the batch is measuring the machine, so it halts."""
    ledger = ledger_module.Ledger(a_manifest())
    for index in range(4):
        ledger.charge(a_call(cell=f"c-{index}"))
    for index in range(4, 6):
        ledger.charge(a_call(cell=f"c-{index}", status="infra-failed"))
    report = ledger.report()
    assert report["denominator"]["infraShare"] == pytest.approx(2 / 6)
    assert report["denominator"]["halt"] is True
    ok, problems = ledger_module.check(a_manifest(), {"entries": ledger.entries})
    assert not ok and any("infrastructure share" in problem for problem in problems)


def test_a_blocked_cell_is_kept_in_the_denominator_and_stops_the_score_being_quotable():
    """Blocked is a third state: not a failure, not a pass, and not silently a smaller run."""
    ledger = ledger_module.Ledger(a_manifest())
    ledger.charge(a_call(cell="c-0"))
    ledger.charge(a_call(cell="c-1", status="blocked", role="agent"))
    report = ledger.report()
    assert report["denominator"]["blocked"] == 1
    assert report["review"]["quotable"] is False
    assert any("blocked" in note for note in report["review"]["notes"])


# ------------------------------------------------------------------------ secrets
def test_a_key_shaped_field_in_an_entry_is_refused():
    ledger = ledger_module.Ledger(a_manifest())
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger.charge(a_call(apiKey="sk-not-a-real-key"))
    assert "key-shaped" in str(error.value)


def test_a_key_shaped_field_in_a_manifest_is_refused(tmp_path):
    path = tmp_path / "bench.json"
    path.write_text(json.dumps(a_manifest(notes={"api_key": "sk-nope"})), encoding="utf-8")
    with pytest.raises(ledger_module.LedgerError) as error:
        ledger_module.load_manifest(path)
    assert "key-shaped" in str(error.value)


# ------------------------------------------------------------------- command line
def test_the_cli_plans_a_ready_lane_without_spending_anything(capsys):
    code = ledger_module.main(["plan", "--manifest", str(LANES / "bfcl" / "bench.json")])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "36 cell(s) planned" in out
    assert "requested-scope" in out
    assert "gpt-sol" in out and "ds" in out
    assert "0 / 3,000,000 tokens" in out, out


def test_the_cli_reports_a_blocked_lane_as_not_runnable(capsys):
    code = ledger_module.main(["plan", "--manifest", str(LANES / "harbor" / "bench.json")])
    captured = capsys.readouterr()
    assert code == 1, captured.out
    assert "blocked" in captured.err, (
        "a blocked lane must say so on the failure stream, not pass as a plan")


def test_the_cli_checks_a_saved_ledger(tmp_path, capsys):
    ledger = ledger_module.Ledger(ledger_module.load_manifest(LANES / "bfcl" / "bench.json"))
    for index in range(36):
        ledger.charge({"cell": f"c-{index}", "role": "agent", "pool": "ds",
                       "status": "scored", "tokens": {"input": 100, "output": 20}})
    saved = ledger.write(tmp_path / "ledger.json")
    code = ledger_module.main(["check", "--manifest", str(LANES / "bfcl" / "bench.json"),
                               "--ledger", str(saved)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "score over planned denominator: 100.0% (36/36)" in out
    assert "agent 4,320" in out


def test_a_ledger_that_covers_half_the_frame_is_red_not_green(tmp_path, capsys):
    """A CI that goes green on 1 of 2 cells is how a partial run becomes a result."""
    ledger = ledger_module.Ledger(ledger_module.load_manifest(LANES / "tau2" / "bench.json"))
    ledger.charge({"cell": "arm-0", "role": "agent", "pool": "ds", "status": "scored",
                   "tokens": {"input": 10, "output": 2}})
    saved = ledger.write(tmp_path / "ledger.json")
    code = ledger_module.main(["check", "--manifest", str(LANES / "tau2" / "bench.json"),
                               "--ledger", str(saved)])
    captured = capsys.readouterr()
    assert code == 1, "a half-covered frame must not exit 0: " + captured.out
    assert "never attempted" in captured.err
    assert "60.0%" not in captured.out


def test_the_cli_refuses_a_ledger_that_spends_past_the_declared_ceiling(tmp_path, capsys):
    manifest = a_manifest(budgets={"ds": 100})
    manifest_path = tmp_path / "bench.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    saved = tmp_path / "ledger.json"
    saved.write_text(json.dumps({"entries": [
        {"cell": f"c-{i}", "role": "agent", "pool": "ds", "status": "scored",
         "tokens": {"input": 60, "output": 0}} for i in range(2)]}), encoding="utf-8")
    code = ledger_module.main(["check", "--manifest", str(manifest_path),
                               "--ledger", str(saved)])
    captured = capsys.readouterr()
    assert code == 2, (
        "the ledger charges 120 against a 100 ceiling, so loading it must fail rather than "
        "report an over-spend as a finished run: " + captured.out)
