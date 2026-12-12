"""`eval run`'s adapter: one sample, one profile, one stated budget, one verdict.

This is the branch D0 left unbuilt. `eval selftest` proves fixtures; `run` proves a **turn**
— it spawns the product's own `pet-harness`, hands it a provider the caller named, holds it
to a request ceiling and a wall clock, and then grades the tree with a verifier that runs
after the harness is gone.

What it does not do is drive the turn itself. The one real-turn driver in this tree is
`lanes/fx1/run_scenario.py` (store, workspace, baseline, request tap, external verifier,
bundle) and this module calls it. A second copy of that machinery would agree with the
first only until someone edited one of them, and then two bundles would disagree about
what "the same run" means.

So the division of labour is:

    lanes/fx1/run_scenario.py   runs the turn, writes the bundle, judges the spec's own
                                terminal expectations
    lanes/real/run_one.py       states the budget and the profile, then judges the bundle
                                against what **this sample** was for
    eval/verify.py              counts the cells (the one denominator rule in the tree)

The second judgement exists because a run can be perfectly well formed and still not be
the sample that was asked for: a budget-control sample is *supposed* to stop at the
ceiling, and a counterfactual sample is *supposed* to be rejected. Declaring that in the
suite — `realSample.expect` — is what makes "it did what it was planned to do" checkable
instead of a sentence in a report.

    python lanes/real/run_one.py --suite real-smoke-pass --profile <resolved path> \\
        --budget-requests 4 --wall-clock-ms 120000 --out <run dir> \\
        --scoreboard <run dir>/scoreboard.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
LANES = HERE.parent
EVAL_ROOT = LANES.parent
REPO_ROOT = EVAL_ROOT.parent
for entry in (REPO_ROOT, LANES / "fx1"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import run_scenario  # noqa: E402  (the one real-turn driver; it sets up its own imports)
import scenario_spec  # noqa: E402
from eval import bundle as eval_bundle  # noqa: E402
from eval import core, profile as profile_module, runner, verify  # noqa: E402


class RunError(RuntimeError):
    """The sample cannot be run as declared. Never a verdict about the turn."""


#: 一轮在预算之外**还可以**花的那一次请求：收尾请求（无工具、只把答案交回来）。
#: `pet-harness help` 与 `crates/pet-loop` 的 `wrap_up_answer` 是同一条语义，这里只是把它
#: 写成判据能读的数：spec 声明 `maxRequests = 4` 时，一轮合法的总调用上限是 4 + 1 = 5。
WRAP_UP_ALLOWANCE = 1

#: 两组判据（报告按组写，绝不合成一句"产品失败"）。
GROUP_DELIVERY = "delivery"
GROUP_BUDGET = "budget"


def legal_call_cap(budgets) -> int | None:
    """这一轮合法的**总**模型调用上限（工作请求 + 收尾请求）；读不出就 ``None``。"""
    effective = (budgets or {}).get("effective") or budgets or {}
    try:
        work = int(effective["maxRequests"])
    except (KeyError, TypeError, ValueError):
        return None
    return work + WRAP_UP_ALLOWANCE


def load_sample(suite: dict) -> dict:
    """The suite's `realSample` block, and the spec it names."""
    sample = suite.get("realSample")
    if not sample:
        raise RunError(f"suite {suite.get('suiteId')!r} declares no `realSample`, so there "
                       "is nothing for `run` to execute")
    spec_path = Path(sample["spec"])
    if not spec_path.is_absolute():
        spec_path = EVAL_ROOT / sample["spec"]
    if not spec_path.is_file():
        raise RunError(f"suite {suite.get('suiteId')!r} names {spec_path}, which is absent")
    if not sample.get("expect"):
        raise RunError(f"suite {suite.get('suiteId')!r} declares no `expect`: a run with "
                       "nothing declared about its ending cannot be judged")
    return {"specPath": spec_path, "expect": dict(sample["expect"]), "sample": sample}


def clamp_budgets(spec, budget_requests: int, wall_clock_ms: int) -> dict:
    """Narrow the spec's budgets to what this run was given, never widen them.

    A sample states what it needs; an `eval run` states what it may spend. The smaller one
    wins, and both numbers are recorded, because "it stopped because the gate said one
    request" and "it stopped because the sample was small" are different facts.
    """
    budgets = spec.raw["budgets"]
    declared = {"maxRequests": int(budgets["maxRequests"]),
                "maxTokens": int(budgets.get("maxTokens") or 0),
                "wallClockMs": int(budgets["wallClockMs"])}
    budgets["maxRequests"] = min(declared["maxRequests"], int(budget_requests))
    budgets["wallClockMs"] = min(declared["wallClockMs"], int(wall_clock_ms))
    # `capRequests`/`capTokens` are the *total* gate the spec states, and they move with
    # the ceiling that is actually in force: a gate left at 16 requests while the run is
    # held to 1 would describe a run that did not happen.
    budgets["capRequests"] = budgets["maxRequests"]
    if declared["maxTokens"]:
        budgets["capTokens"] = budgets["maxRequests"] * declared["maxTokens"]
    return {"declared": declared,
            "effective": {"maxRequests": budgets["maxRequests"],
                          "maxTokens": budgets.get("maxTokens"),
                          "wallClockMs": budgets["wallClockMs"]},
            "requested": {"maxRequests": int(budget_requests),
                          "wallClockMs": int(wall_clock_ms)}}


def write_profile_artifacts(profile, cell_root: Path, sample_name: str) -> dict:
    """The two documents the driver needs, written outside the cell so `prepare` keeps them.

    Neither contains a credential: the model declaration is facts, the turns file is a
    script. The key reaches the child only through its environment.
    """
    holder = cell_root.parent / "_profile"
    holder.mkdir(parents=True, exist_ok=True)
    model_config = holder / "model-config.json"
    core.write_json(model_config, profile.model_config())
    return {"modelConfig": str(model_config), "holder": str(holder)}


def write_turns(spec, holder: Path) -> str | None:
    turns = spec.raw.get("scriptedTurns")
    if not turns:
        return None
    path = holder / f"turns-{spec.sample}.json"
    core.write_json(path, {"sample": spec.sample, "turns": turns,
                           "note": "answers are a script; the run proves the branch, not "
                                   "a model"})
    return str(path)


def judge(bundle: dict | None, expect: dict, summary: dict,
          controls: dict | None = None, budgets: dict | None = None) -> tuple:
    """`(status, failedCriteria, facts)` for one finished attempt.

    Every entry in `failedCriteria` names a fact that was measured and did not hold. A cell
    is a pass only when that list is empty, which is the same rule `verify.py` applies to
    the suite and the same rule the standard applies to a report.

    **两件不同的事，两组判据**（Astra 终审 P2）：交付（产物 + 终态 + verifier + 残留进程/
    凭据）回答"这一轮把活干成了吗"；预算（`maxModelCalls`）回答"它花了多少请求"。criteria
    带组名前缀（`delivery:` / `budget:`），`facts` 里另有 `deliveryOk` / `budgetOk` 两个
    布尔与两个上限读数，报告因此不会把"交付成功但调用数超旧上限"写成一句产品失败。

    `budgets` 是这一轮生效的预算（`clamp_budgets` 的产物）：给了就按"工作请求 + 收尾请求"
    推合法上限（`legal_call_cap`），没给就退回 suite 声明的 `maxModelCalls`。
    """
    failed = []
    facts = {"cause": None, "terminalOk": False, "verifierVerdict": None,
             "modelCalls": None, "tapRequests": 0, "realProviderCalls": 0,
             "terminalState": summary.get("terminalState"), "budgetStop": False}
    if bundle is None:
        return verify.INFRA, ["no-bundle"], facts
    # Which ending happened is not read off the bundle's top level: the driver records it
    # in `run/controls.json`, next to the facts it compared, so the classification and its
    # evidence stay in one file.
    rows = (controls or {}).get("terminalExpectations") or         bundle.get("terminalExpectations") or []
    chosen = next((row for row in rows if row.get("applies")), None)
    if chosen is None:
        failed.append("no-terminal-expectation-applied")
    else:
        facts["cause"] = chosen.get("outcome")
        facts["terminalOk"] = bool(chosen.get("holds"))
        if not facts["terminalOk"]:
            failed.append(f"terminal-expectation:{facts['cause']}")
    facts["budgetStop"] = facts["cause"] == "budget-exhausted"
    verifier = (bundle.get("verifier") or {})
    facts["verifierVerdict"] = verifier.get("verdict")
    facts["tapRequests"] = int((bundle.get("tap") or {}).get("requests") or 0)
    facts["realProviderCalls"] = int(
        (bundle.get("provider") or {}).get("realProviderCalls") or 0)
    facts["modelCalls"] = ((bundle.get("usage") or {}).get("summary") or {}).get("modelCalls")
    if facts["modelCalls"] is None:
        facts["modelCalls"] = summary.get("modelCalls")

    # 两组分开记。`delivery` 回答"这一轮把活干成了吗"，`budget` 回答"它花了多少请求"——
    # 交付成功但调用数超上限，不是产品失败，也不能被那一行混成产品失败。
    delivery_failed: list[str] = []
    budget_failed: list[str] = []
    if bundle.get("leftoverProcesses"):
        delivery_failed.append(f"leftover-processes:{len(bundle['leftoverProcesses'])}")
    if bundle.get("secretsLeaked"):
        delivery_failed.append("credential-in-the-bundle")
    if expect.get("cause") and facts["cause"] != expect["cause"]:
        delivery_failed.append(f"cause:{facts['cause']}!={expect['cause']}")
    if expect.get("verifier") and facts["verifierVerdict"] != expect["verifier"]:
        delivery_failed.append(f"verifier:{facts['verifierVerdict']}!={expect['verifier']}")
    declared_cap = expect.get("maxModelCalls")
    derived_cap = legal_call_cap(budgets) if budgets else None
    # 合法上限 = 工作请求 + 收尾请求（`legal_call_cap`）。没有预算读数时退回 suite 声明。
    cap = derived_cap if derived_cap is not None else (
        int(declared_cap) if declared_cap is not None else None)
    if cap is not None:
        if facts["modelCalls"] is None:
            budget_failed.append("modelCalls:unknown")
        elif int(facts["modelCalls"]) > cap:
            budget_failed.append(f"modelCalls:{facts['modelCalls']}>{cap}")
    facts["deliveryOk"] = not delivery_failed
    facts["budgetOk"] = not budget_failed
    facts["declaredMaxModelCalls"] = declared_cap
    facts["legalMaxModelCalls"] = cap
    failed = ([f"{GROUP_DELIVERY}:{row}" for row in delivery_failed]
              + [f"{GROUP_BUDGET}:{row}" for row in budget_failed])
    return (verify.PASS if not failed else verify.FAIL), failed, facts


def run(args) -> dict:
    suite = runner.load_suite(args.suite)
    if "run" not in (suite.get("modes") or []):
        raise RunError(f"suite {args.suite!r} does not declare mode 'run'")
    profile = profile_module.load_profile(args.profile)
    sample = load_sample(suite)
    spec = scenario_spec.load(sample["specPath"])
    stale = run_scenario.stale_pins(spec)
    out_dir = Path(args.out)
    label = args.label or args.suite
    cell = SimpleNamespace(root=out_dir / label / spec.sample)
    artifacts = write_profile_artifacts(profile, cell.root, spec.sample)
    holder = Path(artifacts["holder"])
    budgets = clamp_budgets(spec, args.budget_requests, args.wall_clock_ms)
    if stale:
        return _refuse(out_dir, args, spec, profile, budgets, stale)
    turns_path = write_turns(spec, holder)
    if profile.endpoint_mode == "scripted" and not turns_path:
        raise RunError(f"{spec.sample} has no `scriptedTurns`, so the scripted profile has "
                       "nothing to answer with")

    identity_before = eval_bundle.identity()
    driver_args = SimpleNamespace(
        label=label, out=str(out_dir), endpoint=profile.endpoint_mode,
        upstream=profile.base_url or "", api_key_env=profile.credential_env,
        model=profile.model, provider=profile.provider,
        model_config=artifacts["modelConfig"], fake_turns=turns_path or "",
        fake_text=("（基础设施演练：回答由本地脚本给出，不代表任何模型行为。）"),
        force=False, inherit_from=None,
        process_timeout=str(max(60, budgets["effective"]["wallClockMs"] // 1000 + 30)),
        verifier_timeout=str(900))
    started = time.time()
    driver_code = run_scenario.execute(spec, driver_args)
    seconds = round(time.time() - started, 2)
    identity_after = eval_bundle.identity()

    bundle_path = cell.root / "bundle.json"
    bundle = core.read_json(bundle_path) if bundle_path.is_file() else None
    summary_path = cell.root / "run" / "summary.json"
    summary = core.read_json(summary_path) if summary_path.is_file() else {}
    controls_path = cell.root / "run" / "controls.json"
    controls = core.read_json(controls_path) if controls_path.is_file() else None
    status, failed, facts = judge(bundle, sample["expect"], summary, controls, budgets)
    cell_row = {
        "cellId": f"{spec.scenario}/{spec.sample}@{spec.attempt}",
        "scenario": spec.scenario, "sample": spec.sample, "attempt": spec.attempt,
        "status": status,
        "failedCriteria": failed,
        "reason": None if status == verify.PASS else "; ".join(failed),
        "exitCode": (bundle or {}).get("judged", {}).get("exitCode"),
        "terminalState": facts["terminalState"],
        "cause": facts["cause"],
        "modelCalls": facts["modelCalls"],
        "tapRequests": facts["tapRequests"],
        "realProviderCalls": facts["realProviderCalls"],
        "budgetStop": facts["budgetStop"],
        "verifierVerdict": facts["verifierVerdict"],
        "deliveryOk": facts.get("deliveryOk"),
        "budgetOk": facts.get("budgetOk"),
        "declaredMaxModelCalls": facts.get("declaredMaxModelCalls"),
        "legalMaxModelCalls": facts.get("legalMaxModelCalls"),
        "verifierExitCode": (bundle or {}).get("verifier", {}).get("exitCode"),
        "harnessBinaryDigest": identity_after.get("harnessBinaryDigest"),
        "bundle": str(bundle_path) if bundle_path.is_file() else None,
    }
    payload = {
        "command": "run-sample",
        "suiteId": args.suite,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "seconds": seconds,
        "driverExitCode": driver_code,
        "profile": profile.record(),
        "budget": budgets,
        "expect": sample["expect"],
        "cell": cell_row,
        "binary": {"digestAtStart": identity_before.get("harnessBinaryDigest"),
                   "digestAtEnd": identity_after.get("harnessBinaryDigest"),
                   "changedDuringRun": (identity_before.get("harnessBinaryDigest")
                                        != identity_after.get("harnessBinaryDigest"))},
        "spec": {"path": str(spec.path), "scenario": spec.scenario,
                 "sample": spec.sample, "attempt": spec.attempt},
    }
    core.write_json(cell.root / "real-run.json", payload)
    scoreboard = {
        "suiteId": args.suite,
        "generatedAt": payload["generatedAt"],
        "cells": [cell_row],
        "totals": {"cells": 1,
                   "realProviderCalls": facts["realProviderCalls"],
                   "tapRequests": facts["tapRequests"]},
        "source": "eval run",
    }
    core.write_json(Path(args.scoreboard), scoreboard)
    print(json.dumps({"cells": 1,
                      "passed": 1 if status == verify.PASS else 0,
                      "failed": 0 if status == verify.PASS else 1,
                      "cause": facts["cause"], "modelCalls": facts["modelCalls"],
                      "tapRequests": facts["tapRequests"],
                      "realProviderCalls": facts["realProviderCalls"],
                      "verifier": facts["verifierVerdict"],
                      "budgetStop": facts["budgetStop"],
                      "scoreboard": str(args.scoreboard)}, ensure_ascii=False))
    return payload


def _refuse(out_dir: Path, args, spec, profile, budgets, stale) -> dict:
    """A drifted pin is `stale`, not a failure of the turn: nothing was graded."""
    cell_row = {"cellId": f"{spec.scenario}/{spec.sample}@{spec.attempt}",
                "scenario": spec.scenario, "sample": spec.sample, "attempt": spec.attempt,
                "status": verify.STALE,
                "reason": "the spec drifted from what it pins: " + ", ".join(
                    f"{row['what']}={row['actual']}" for row in stale),
                "failedCriteria": ["pin"]}
    core.write_json(Path(args.scoreboard),
                    {"suiteId": args.suite, "cells": [cell_row], "totals": {"cells": 1},
                     "source": "eval run"})
    print(json.dumps({"cells": 1, "passed": 0, "failed": 0, "stale": 1,
                      "scoreboard": str(args.scoreboard)}, ensure_ascii=False))
    return {"command": "run-sample", "cell": cell_row, "budget": budgets,
            "profile": profile.record()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="run one eval sample for real")
    parser.add_argument("--suite", required=True)
    parser.add_argument("--profile", required=True,
                        help="resolved profile path (checked by the caller)")
    parser.add_argument("--budget-requests", required=True, type=int)
    parser.add_argument("--wall-clock-ms", required=True, type=int)
    parser.add_argument("--out", required=True)
    parser.add_argument("--scoreboard", required=True)
    parser.add_argument("--label", default=None)
    args = parser.parse_args(argv)
    try:
        run(args)
    except (RunError, profile_module.ProfileError, scenario_spec.ScenarioSpecError) as error:
        print(f"run_one: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
