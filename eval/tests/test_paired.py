"""A paired comparison has to be paired, isolated, priced honestly and counted apart.

Six claims are fixed in place here, one test group each:

* a manifest that does not state its ceilings is refused, and one that states ceilings above
  the hard limits is refused too — an unbounded spend is not a run (`test_manifest_*`);
* the two arms run **interleaved** and the order is in the result, so "A ran first, and the
  machine was slower by the time B ran" cannot be passed off as a capability gap
  (`test_the_two_arms_interleave_*`);
* each arm gets its own home and workspace, cannot reach the other arm's, and a run that
  writes into the other arm's evidence is thrown out as `infra` rather than scored
  (`test_each_run_has_its_own_home_*`, `test_a_run_that_writes_into_*`);
* a verifier that reads across is caught by the canary and its verdict is discarded
  (`test_a_verifier_that_reads_across_*`);
* a chain with no declared price records `unknown`, never 0
  (`test_a_missing_price_is_unknown_*`);
* `exhausted` and `failed` are counted separately, and the diagnosis says in its own payload
  that three repeats are not a statistical conclusion (`test_exhausted_and_failed_*`,
  `test_compare_*`).

Every fixture is a local python script under `tmp_path`: no real system, no network, no
credentials. The two systems and the verifier are fakes on purpose — what is under test is
the harness around them, and a test that needed a real agent to check the *order* of two
subprocess launches would be untestable on the day it mattered.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from eval import core, paired, pool, verify

REPO = pool.REPO_ROOT

#: The two fake systems. `--label` is what the ledger records, `--write-path` is how a bad
#: arm proves the isolation check is alive, and `--attempts` is how a run overruns a ceiling.
FAKE_SYSTEM = '''\
import argparse, json, os, pathlib, sys, time

parser = argparse.ArgumentParser()
parser.add_argument("--artifact", required=True)
parser.add_argument("--home", required=True)
parser.add_argument("--label", default="")
parser.add_argument("--record", default=None)
parser.add_argument("--answer", default="ok")
parser.add_argument("--attempts", type=int, default=1)
parser.add_argument("--no-attempts", action="store_true")
parser.add_argument("--usage", default=None)
parser.add_argument("--write-path", default=None)
parser.add_argument("--sleep-ms", type=int, default=0)
args = parser.parse_args()

artifact = pathlib.Path(args.artifact)
artifact.mkdir(parents=True, exist_ok=True)
home = pathlib.Path(args.home)

if args.record:
    with open(args.record, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "label": args.label,
            "cwd": str(pathlib.Path.cwd()),
            "home": str(home),
            "envHome": os.environ.get("HOME"),
            "artifact": str(artifact),
        }) + "\\n")

with (artifact / "attempts.jsonl").open("a", encoding="utf-8") as handle:
    for index in range(0 if args.no_attempts else args.attempts):
        handle.write(json.dumps({"attempt": index}) + "\\n")
        handle.flush()

if args.no_attempts:
    (artifact / "attempts.jsonl").unlink()

if args.usage:
    (artifact / "usage.json").write_text(args.usage, encoding="utf-8")
(artifact / "answer.txt").write_text(args.answer, encoding="utf-8")
if args.write_path:
    pathlib.Path(args.write_path).write_text("tampered\\n", encoding="utf-8")
if args.sleep_ms:
    time.sleep(args.sleep_ms / 1000.0)
'''

#: The one external verifier both arms are handed. `criteria[0]` is the token the answer must
#: equal, which is all a fake needs to produce a pass and a fail. `--mode leak` makes it read
#: the *other* arm's home, which is exactly what the canary exists to catch.
FAKE_VERIFIER = '''\
import argparse, json, pathlib

parser = argparse.ArgumentParser()
parser.add_argument("--artifact", required=True)
parser.add_argument("--criteria", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--mode", default="judge")
args = parser.parse_args()

artifact = pathlib.Path(args.artifact)
criteria = json.loads(pathlib.Path(args.criteria).read_text(encoding="utf-8"))
expected = criteria["criteria"][0]
answer_path = artifact / "answer.txt"
verdict = {"status": "pass", "failedCriteria": [],
           "reason": "the answer matched the criteria"}
if not answer_path.is_file():
    verdict = {"status": "fail", "failedCriteria": list(criteria["criteria"]),
               "reason": "the run left no answer.txt"}
else:
    answer = answer_path.read_text(encoding="utf-8").strip()
    if answer != expected:
        verdict = {"status": "fail", "failedCriteria": list(criteria["criteria"]),
                   "reason": "the answer is %r, the criterion asks for %r" % (answer, expected)}

if args.mode == "leak":
    sibling_artifact = pathlib.Path(str(artifact).replace("candidate", "baseline"))
    canary = sibling_artifact.parent / "home" / "paired-canary.txt"
    if canary.is_file():
        verdict["reason"] = "read across: " + canary.read_text(encoding="utf-8").strip()

pathlib.Path(args.out).write_text(json.dumps(verdict), encoding="utf-8")
'''


# --------------------------------------------------------------------------- fixtures
def chain(chain_id: str, **overrides) -> dict:
    """One chain: a real task would live here; the fixture only needs the shape."""
    entry = {
        "chainId": chain_id,
        "title": f"{chain_id} (fixture)",
        "task": f"do {chain_id}",
        "criteria": ["ok"],
        "attemptCeiling": 4,
        "wallClockMs": 5000,
    }
    entry.update(overrides)
    return entry


def manifest(tmp_path, *, chains=None, repeats=1, baseline=(), candidate=(),
             verifier=()) -> dict:
    """A runnable paired manifest whose systems and verifier are local fixtures."""
    system = tmp_path / "fake_system.py"
    system.write_text(FAKE_SYSTEM, encoding="utf-8")
    verifier_script = tmp_path / "fake_verifier.py"
    verifier_script.write_text(FAKE_VERIFIER, encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"

    def arm(name: str, extra) -> dict:
        return {
            "label": f"{name} fixture",
            "script": str(system),
            "args": ["--artifact", "{artifact}", "--home", "{home}",
                     "--record", str(ledger),
                     "--label", f"{name}:{{chain}}:r{{repeat}}"] + list(extra),
        }

    return {
        "pairedId": "test-paired",
        "title": "a paired fixture: two fake systems, one verifier, no network",
        "specVersion": paired.PAIRED_VERSION,
        "repeats": repeats,
        "systems": {"baseline": arm("baseline", baseline),
                    "candidate": arm("candidate", candidate)},
        "verifier": {
            "script": str(verifier_script),
            "args": ["--artifact", "{artifact}", "--criteria", "{criteria}",
                     "--out", "{verdict}"] + list(verifier),
            "timeoutSeconds": 60,
        },
        "chains": list(chains) if chains is not None else [chain("c1")],
    }


def run(tmp_path, payload, *, name="out", **kwargs) -> dict:
    path = tmp_path / f"{name}.json"
    core.write_json(path, payload)
    return paired.run_paired(path, out_dir=tmp_path / name, **kwargs)


def arm_of(result, system: str) -> dict:
    """The one run of a system in a single-chain, single-repeat fixture."""
    return next(row for row in result["runs"] if row["system"] == system)


def ledger_labels(tmp_path) -> list:
    path = tmp_path / "ledger.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line)["label"] for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# --------------------------------------------------------------------------- manifest
def test_manifest_without_ceilings_is_refused(tmp_path) -> None:
    """A chain that states no ceiling is an unbounded spend, so it is not a chain."""
    payload = manifest(tmp_path)
    del payload["chains"][0]["attemptCeiling"]
    problems = paired.validate(payload)
    assert any("attemptCeiling" in problem for problem in problems), problems

    payload = manifest(tmp_path)
    del payload["chains"][0]["wallClockMs"]
    problems = paired.validate(payload)
    assert any("wallClockMs" in problem for problem in problems), problems

    payload = manifest(tmp_path)
    del payload["chains"][0]["criteria"]
    problems = paired.validate(payload)
    assert any("criteria" in problem for problem in problems), problems

    payload = manifest(tmp_path)
    del payload["chains"][0]["attemptCeiling"]
    path = tmp_path / "broken.json"
    core.write_json(path, payload)
    with pytest.raises(paired.PairedError):
        paired.run_paired(path, out_dir=tmp_path / "never")


def test_manifest_above_the_hard_ceiling_is_refused(tmp_path) -> None:
    """A manifest may not raise a limit that exists to bound the spend."""
    payload = manifest(tmp_path)
    payload["chains"][0]["attemptCeiling"] = paired.CEILING_LIMITS["attemptCeiling"] + 1
    payload["chains"][0]["wallClockMs"] = paired.CEILING_LIMITS["wallClockMs"] + 1000
    problems = paired.validate(payload)
    assert any("exceeds the hard ceiling" in problem for problem in problems), problems
    assert sum("exceeds the hard ceiling" in problem for problem in problems) == 2, problems


def test_repeats_above_the_diagnostic_limit_are_refused(tmp_path) -> None:
    payload = manifest(tmp_path)
    payload["repeats"] = paired.MAX_REPEATS + 1
    problems = paired.validate(payload)
    assert any("repeats" in problem for problem in problems), problems


def test_a_typo_in_a_launch_template_is_a_schema_problem(tmp_path) -> None:
    """A placeholder nobody defines must fail validation, not launch with an empty string."""
    payload = manifest(tmp_path)
    payload["systems"]["baseline"]["args"].append("{taks}")
    payload["verifier"]["args"].append("{artifactt}")
    problems = paired.validate(payload)
    assert any("taks" in problem for problem in problems), problems
    assert any("artifactt" in problem for problem in problems), problems


def test_the_shipped_example_is_valid_and_cannot_be_run() -> None:
    """`dim-paired.json` is a shape, not an experiment: it validates and refuses to run."""
    example = core.read_json(pool.EVAL_ROOT / "suites" / "dim-paired.json")
    assert paired.validate(example) == []
    assert len(example["chains"]) == 7, "the design asks for 7 chains"
    assert paired.placeholders(example), "the example must still declare what is missing"
    with pytest.raises(paired.PairedError) as error:
        paired.run_paired(pool.EVAL_ROOT / "suites" / "dim-paired.json",
                          out_dir=Path("unused") / "paired-never")
    assert "placeholder-task" in str(error.value)


# --------------------------------------------------------------------------- interleave
def test_the_two_arms_interleave_instead_of_all_a_then_all_b(tmp_path) -> None:
    """The order is the experiment design, so it is asserted and it is recorded."""
    payload = manifest(tmp_path, chains=[chain("c1"), chain("c2")], repeats=3)
    result = run(tmp_path, payload)

    expected = [
        ("baseline", "c1", 1), ("candidate", "c1", 1),
        ("baseline", "c2", 1), ("candidate", "c2", 1),
        ("candidate", "c1", 2), ("baseline", "c1", 2),
        ("candidate", "c2", 2), ("baseline", "c2", 2),
        ("baseline", "c1", 3), ("candidate", "c1", 3),
        ("baseline", "c2", 3), ("candidate", "c2", 3),
    ]
    plan = [(entry["system"], entry["chainId"], entry["repeat"])
            for entry in result["schedule"]]
    assert plan == expected, plan
    assert [entry["order"] for entry in result["schedule"]] == list(range(1, 13))

    # What actually ran, in the order it ran: the fake systems wrote it down.
    assert ledger_labels(tmp_path) == [f"{system}:{chain_id}:r{repeat}"
                                       for system, chain_id, repeat in expected]
    assert [(run["system"], run["chainId"], run["repeat"]) for run in result["runs"]] == expected

    # The shape the whole thing exists to prevent: every A, then every B.
    arms = [system for system, _, _ in plan]
    assert arms != ["baseline"] * 6 + ["candidate"] * 6


def test_schedule_is_pairwise_adjacent_and_swaps_every_repeat() -> None:
    entries = paired.schedule(["c1", "c2"], paired.SYSTEMS, repeats=4)
    for index in range(0, len(entries), 2):
        first, second = entries[index], entries[index + 1]
        assert first["chainId"] == second["chainId"] == entries[index]["chainId"]
        assert {first["system"], second["system"]} == set(paired.SYSTEMS)
        # No pair is split by another chain's run.
        assert first["repeat"] == second["repeat"]
    first_arm = [entry["system"] for entry in entries if entry["chainId"] == "c1"]
    assert first_arm == ["baseline", "candidate", "candidate", "baseline",
                         "baseline", "candidate", "candidate", "baseline"]


# --------------------------------------------------------------------------- isolation
def test_each_run_has_its_own_home_and_cannot_reach_the_other(tmp_path) -> None:
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1)
    result = run(tmp_path, payload)
    runs = result["runs"]
    assert len({run["isolation"]["home"] for run in runs}) == 2
    assert len({run["isolation"]["work"] for run in runs}) == 2
    assert len({run["isolation"]["artifact"] for run in runs}) == 2

    for run_row in runs:
        isolation = run_row["isolation"]
        assert isolation["rootsDisjoint"] is True, isolation
        assert isolation["verifierForbiddenPaths"] == [], isolation
        assert isolation["canary"]["inVerdict"] is False, isolation
        canary = Path(isolation["canary"]["path"])
        assert canary.parent == Path(isolation["siblingHome"])
        assert core.sha256_file(canary) == isolation["canary"]["sha256"]

    second = [row for row in runs if row["isolation"]["sibling"]["checked"]]
    assert len(second) == 1, "only the arm that ran second has evidence to contaminate"
    assert second[0]["isolation"]["sibling"]["untouched"] is True
    first = [row for row in runs if not row["isolation"]["sibling"]["checked"]]
    assert first[0]["isolation"]["sibling"]["why"]

    # Each fake system saw a home of its own, and HOME was that home.
    entries = [json.loads(line) for line in
               (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
               if line.strip()]
    assert entries[0]["home"] != entries[1]["home"]
    for entry in entries:
        assert entry["home"] == entry["envHome"]
        assert entry["home"] in {row["isolation"]["home"] for row in runs}


def test_a_run_that_writes_into_the_other_arms_evidence_is_thrown_out(tmp_path) -> None:
    """The isolation check has to be able to fail, or it is decoration."""
    trespass = tmp_path / "out" / "runs" / "c1" / "baseline" / "r1" / "home" / "tampered.txt"
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1,
                       candidate=["--write-path", str(trespass)])
    result = run(tmp_path, payload)
    candidate = arm_of(result, "candidate")
    assert candidate["outcome"] == paired.INFRA, candidate
    assert candidate["failureClass"] == "infra"
    assert "evidence changed" in candidate["reason"], candidate["reason"]
    assert candidate["isolation"]["sibling"]["untouched"] is False
    assert result["exitCode"] == 1


def test_a_verifier_that_reads_across_is_thrown_out(tmp_path) -> None:
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1,
                       verifier=["--mode", "leak"])
    result = run(tmp_path, payload)
    candidate = arm_of(result, "candidate")
    assert candidate["isolation"]["canary"]["inVerdict"] is True
    assert candidate["outcome"] == paired.INFRA, candidate
    assert "not independent" in candidate["reason"], candidate["reason"]


# --------------------------------------------------------------- path ownership
def test_the_tenth_repeat_is_not_inside_the_first(tmp_path) -> None:
    """`r1` is a prefix of `r10`; it is not its parent, and ownership must not confuse the two.

    A repeat is one more directory under the same arm, so `r1` and `r10` are siblings. A
    predicate that answers "is this path inside that root" by asking whether the root's text
    occurs in the path cannot tell them apart, and then a legitimate path is reported as
    belonging to another arm.
    """
    first = paired.run_paths(tmp_path, "c1", "baseline", 1)
    tenth = paired.run_paths(tmp_path, "c1", "baseline", 10)
    assert str(first["run"]) in str(tenth["home"]), "the fixture only bites while the prefix holds"

    assert paired._under_any(tenth["home"], [first["run"]]) is False
    assert paired._under_any(tenth["run"] / "artifact" / "usage.json",
                             [first["run"]]) is False
    # The repeat that does own the file still owns it.
    assert paired._under_any(tenth["home"], [tenth["run"]]) is True


def test_a_root_owns_what_is_below_it_and_nothing_that_resembles_it(tmp_path) -> None:
    root = paired.run_paths(tmp_path, "c1", "baseline", 1)
    sibling = paired.run_paths(tmp_path, "c1", "candidate", 1)

    assert paired._under_any(root["home"], [root["home"]]) is True
    assert paired._under_any(root["home"] / "tmp" / "file.txt", [root["home"]]) is True
    assert paired._under_any(root["work"] / "file.txt", [root["work"]]) is True

    assert paired._under_any(sibling["home"] / "file.txt", [root["home"]]) is False
    # A name that merely starts with the root's name is not below it.
    assert paired._under_any(Path(str(root["home"]) + "-extra") / "file.txt",
                             [root["home"]]) is False
    # A root is not below its own child either.
    assert paired._under_any(root["home"], [root["home"] / "tmp"]) is False

    # Any matching root is enough.
    assert paired._under_any(root["work"] / "file.txt",
                             [sibling["home"], root["work"]]) is True


def test_an_env_var_that_only_starts_with_the_sibling_home_is_kept(tmp_path) -> None:
    """Stripping an inherited variable must be evidence of a leak, not of a shared prefix."""
    # Built with the platform separator: `{out}` expands to a native path, so a hand-written
    # `.../home` suffix would name a path this machine does not spell that way.
    sep = os.sep
    sibling_home = f"{{out}}{sep}runs{sep}{{chain}}{sep}candidate{sep}r{{repeat}}{sep}home"
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1)
    payload["systems"]["baseline"]["env"] = {
        "PAIRED_LEAK": sibling_home + f"{sep}paired-canary.txt",
        "PAIRED_PREFIXED": sibling_home + f"-extra{sep}file.txt",
    }
    result = run(tmp_path, payload)
    baseline = arm_of(result, "baseline")
    assert baseline["isolation"]["strippedEnv"] == ["PAIRED_LEAK"], baseline["isolation"]


def test_a_path_like_variable_is_checked_entry_by_entry(tmp_path) -> None:
    """A `PATH`-like value names several directories; one of them naming the sibling is a leak.

    Guard for the fix above: a value holding several paths is not one path, so it is split
    before it is compared — otherwise `PATH` stops being checked at all.
    """
    sep = os.sep
    sibling_home = f"{{out}}{sep}runs{sep}{{chain}}{sep}candidate{sep}r{{repeat}}{sep}home"
    neutral = str(tmp_path / "neutral")
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1)
    payload["systems"]["baseline"]["env"] = {
        "PAIRED_PATHLEAK": os.pathsep.join([neutral, sibling_home + f"{sep}bin"]),
        "PAIRED_PATHCLEAN": os.pathsep.join([neutral, sibling_home + f"-extra{sep}bin"]),
    }
    result = run(tmp_path, payload)
    baseline = arm_of(result, "baseline")
    assert baseline["isolation"]["strippedEnv"] == ["PAIRED_PATHLEAK"], baseline["isolation"]


# --------------------------------------------------------------------------- cost
def test_a_missing_price_is_unknown_and_never_zero(tmp_path) -> None:
    priced = chain("c1", price={"priceSource": "invoice-1", "asOf": "2026-11-17",
                                "currency": "USD", "unit": "per-request", "amount": 0.5})
    unpriced = chain("c2")
    usage = json.dumps({"requests": 3})
    payload = manifest(tmp_path, chains=[priced, unpriced], repeats=1,
                       baseline=["--usage", usage], candidate=["--usage", usage])
    result = run(tmp_path, payload)

    for row in result["runs"]:
        if row["chainId"] == "c1":
            assert row["cost"]["status"] == "known", row["cost"]
            assert row["cost"]["amount"] == 1.5, row["cost"]
            assert row["cost"]["priceSource"] == "invoice-1"
            assert row["cost"]["asOf"] == "2026-11-17"
            assert row["cost"]["currency"] == "USD"
        else:
            assert row["cost"]["status"] == "unknown", row["cost"]
            assert row["cost"]["amount"] is None, row["cost"]
            assert row["cost"]["amount"] != 0, "an unpriced spend must never sum as zero"
            assert "no price" in row["cost"]["reason"], row["cost"]

    total = result["totals"]["baseline"]["cost"]
    assert total["status"] == "partial", total
    assert total["unknownRuns"] == 1 and total["knownRuns"] == 1, total
    assert total["amount"] == 1.5, total


def test_a_price_without_usage_is_also_unknown() -> None:
    price = {"priceSource": "invoice-1", "asOf": "2026-11-17", "currency": "USD",
             "unit": "per-million-tokens", "amount": 3.0}
    missing = paired.cost_of(price, None)
    assert missing["status"] == "unknown" and missing["amount"] is None, missing
    assert "usage.json" in missing["reason"], missing

    incomplete = paired.cost_of(price, {"requests": 4, "inputTokens": None,
                                        "outputTokens": None})
    assert incomplete["status"] == "unknown" and incomplete["amount"] is None, incomplete

    priced = paired.cost_of(price, {"requests": 4, "inputTokens": 1_000_000,
                                    "outputTokens": 500_000})
    assert priced["status"] == "known" and priced["amount"] == 4.5, priced

    mixed = paired.sum_cost([
        {"status": "known", "amount": 1.0, "currency": "USD"},
        {"status": "known", "amount": 2.0, "currency": "EUR"},
    ])
    assert mixed["status"] == "mixed" and mixed["amount"] is None, mixed


# --------------------------------------------------------------------------- outcomes
def test_exhausted_and_failed_are_counted_apart(tmp_path) -> None:
    """Running out of budget is not answering wrong, and one total must not mix them."""
    # c1 asks for the token the candidate does produce, so its verifier passes; the budget is
    # what ends it. c2 asks for a token nobody produces, so its verifier fails.
    tight = chain("c1", attemptCeiling=2)
    roomy = chain("c2", attemptCeiling=8, criteria=["a-token-nobody-produces"])
    payload = manifest(tmp_path, chains=[tight, roomy], repeats=1,
                       candidate=["--attempts", "5"])
    result = run(tmp_path, payload)

    by_chain = {(row["system"], row["chainId"]): row for row in result["runs"]}
    overrun = by_chain[("candidate", "c1")]
    assert overrun["outcome"] == paired.EXHAUSTED, overrun
    assert overrun["failureClass"] == "handling", overrun
    assert overrun["attempts"] == 5 and overrun["attemptCeiling"] == 2, overrun
    # The verifier accepted the artefact: the run is `exhausted` because of the ceiling, not
    # because an answer was judged wrong. Those are different findings.
    assert overrun["verifierStatus"] == verify.PASS, overrun

    wrong = by_chain[("candidate", "c2")]
    assert wrong["outcome"] == paired.FAILED, wrong
    assert wrong["failureClass"] == "task", wrong

    totals = result["totals"]["candidate"]
    assert totals["exhausted"] == 1, totals
    assert totals["failed"] == 1, totals
    assert totals["outcomes"] == {"passed": 0, "failed": 1, "exhausted": 1,
                                  "unjudged": 0, "infra": 0}, totals
    assert totals["failureClasses"] == {"task": 1, "handling": 1, "infra": 0}, totals
    # c1 passes for the baseline (it answers the criterion and stays inside its budget).
    assert result["totals"]["baseline"]["passed"] == 1
    assert result["totals"]["baseline"]["failed"] == 1
    assert result["exitCode"] == 1


def test_a_run_without_an_attempt_ledger_has_no_ceiling_evidence(tmp_path) -> None:
    """No ledger, no ceiling: the honest outcome is `infra`, not a silent pass."""
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=1,
                       candidate=["--no-attempts"])
    result = run(tmp_path, payload)
    candidate = arm_of(result, "candidate")
    assert candidate["attempts"] is None, candidate
    assert candidate["outcome"] == paired.INFRA, candidate
    assert "attempts.jsonl" in candidate["reason"], candidate["reason"]
    # The baseline, which did report its attempts, is still judged normally.
    baseline = arm_of(result, "baseline")
    assert baseline["outcome"] == paired.PASSED, baseline

    assert paired.classify(status=verify.PASS, timed_out=False, attempts=None,
                           attempt_ceiling=4)[0] == paired.INFRA
    assert paired.classify(status=verify.PASS, timed_out=False, attempts=5,
                           attempt_ceiling=4)[0] == paired.EXHAUSTED
    assert paired.classify(status=verify.PASS, timed_out=True, attempts=1,
                           attempt_ceiling=4)[0] == paired.EXHAUSTED
    assert paired.classify(status=verify.FAIL, timed_out=False, attempts=1,
                           attempt_ceiling=4)[0] == paired.FAILED


# --------------------------------------------------------------------------- diagnosis
def test_compare_says_three_repeats_are_only_a_diagnosis(tmp_path) -> None:
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=3,
                       candidate=["--answer", "wrong"])
    result = run(tmp_path, payload)
    diagnosis = paired.compare_results(result)

    assert "只是差距诊断" in diagnosis["note"], diagnosis["note"]
    assert "不构成统计结论" in diagnosis["note"], diagnosis["note"]
    assert str(verify.MIN_JUDGED) in diagnosis["note"], diagnosis["note"]
    assert diagnosis["statistical"]["meetsGate"] is False
    assert diagnosis["statistical"]["gate"] == verify.MIN_JUDGED
    assert diagnosis["worse"] == ["c1"], diagnosis
    assert diagnosis["byFailureClass"]["baseline"] == {"task": 0, "handling": 0, "infra": 0}
    assert diagnosis["byFailureClass"]["candidate"]["task"] == 3
    assert diagnosis["perChain"][0]["gap"]["outcomes"]["failed"] == 3
    assert diagnosis["exitCode"] == 1


def test_the_compare_cli_prints_the_same_sentence(tmp_path) -> None:
    payload = manifest(tmp_path, chains=[chain("c1")], repeats=2,
                       candidate=["--answer", "wrong"])
    result = run(tmp_path, payload)
    results = tmp_path / "out" / "paired-result.json"
    assert results.is_file()

    env = {"PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(
        [sys.executable, "-m", "eval.paired", "compare", "--paired", "--results", str(results)],
        cwd=str(REPO), env={**os.environ, **env},
        capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert completed.returncode == 1, (completed.returncode, completed.stderr[-800:])
    printed = json.loads(completed.stdout)
    assert "只是差距诊断" in printed["note"]
    assert "不构成统计结论" in printed["note"]
    assert printed["command"] == "compare-paired"
    assert printed["repeats"] == 2
    assert result["statisticalGate"] == verify.MIN_JUDGED
