"""C3's frame, budget and dry-run — τ² Chinese airline + retail, offline.

C3 differs from C1 in exactly the places C1 left uncertain, so this module encodes the answers
as checks rather than as prose:

* **The frame is fixed by ids from the pinned pack** (two tasks per domain, first in pack
  order), and the pack digests are verified before anything is claimed. A pack that moved is a
  different benchmark.
* **Three trials per task**, with `pass@1` and `pass^3` defined apart and never reduced to the
  best trial. The denominator is 4 tasks x 3 trials = 12 cells per model, fixed at declaration.
* **Usage certification is per cell and per role.** C1 measured that τ²'s task logs carry agent
  and simulator calls but *not* the communicate judge, and that a rescore reuses cached verdicts
  and therefore issues no judge call at all. A cell whose judge was never observed is
  `uncertified`: reported, never counted as billed.
* **Failure classes never merge**: a zero-request setup event, an infra failure after a request,
  a task failure (reward 0) and a blocked cell are four different things.

Dry-run only: nothing here sends a request. `--verify-ids` needs the pinned checkout; without it
the command exits 2 rather than printing ids it made up.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MANIFEST = HERE / "c3.json"
HARD_CAPS = {"ds": 500_000_000, "gpt-sol": 100_000_000}
INFRA_HALT_SHARE = 0.10


class FrameError(RuntimeError):
    """The manifest cannot be used as written. Never a verdict about a model."""


def load(path: Path = MANIFEST) -> dict:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    for required in ("frame", "roles", "usageCapture", "metrics", "budget",
                     "checkpoint", "failureTaxonomy"):
        if required not in document:
            raise FrameError(f"{path.name} has no {required!r} block")
    return document


def cells(manifest: dict) -> list:
    """Every (domain, packId, model, trial) cell, expanded deterministically."""
    frame = manifest["frame"]
    out = []
    for domain, tasks in frame["tasks"].items():
        for task in tasks:
            for model in frame["models"]:
                for trial in range(1, int(frame["trials"]) + 1):
                    out.append({"cellId": f"{domain}::{task['packId']}::{model}::t{trial}",
                                "domain": domain, "packId": task["packId"],
                                "canonicalTaskId": task["canonicalTaskId"],
                                "model": model, "trial": trial})
    return out


def denominator(manifest: dict) -> dict:
    frame = manifest["frame"]
    per_model = len(frame["tasks"]) * sum(len(tasks) for tasks in frame["tasks"].values()) \
        if False else sum(len(tasks) for tasks in frame["tasks"].values()) * int(frame["trials"])
    declared = int(frame["denominator"]["perModelCells"])
    if per_model != declared:
        raise FrameError(f"the frame expands to {per_model} cells per model, the denominator "
                         f"declares {declared}")
    total = per_model * len(frame["models"])
    if total != int(frame["denominator"]["bothModels"]):
        raise FrameError(f"{total} cells against a declared {frame['denominator']['bothModels']}")
    return {"perModel": per_model, "bothModels": total,
            "tasksPerModel": sum(len(tasks) for tasks in frame["tasks"].values()),
            "trials": int(frame["trials"])}


def pool_budget(manifest: dict) -> dict:
    """Cost per **provider pool**, which is what a key is: the DS key pays the DS agent, every
    simulator call on both arms, and every communicate judge call.

    Summing by agent arm would hide the simulator and judge spend behind the agent's ceiling —
    the exact mistake the review named. Every number here is recomputed from the per-cell caps
    and the per-call token assumptions in the manifest, so it can be checked by hand.
    """
    budget = manifest["budget"]
    if not budget.get("byPool"):
        raise FrameError("the budget is not declared by pool; an arm-based sum under-counts the "
                         "simulator and judge calls that run on the same key")
    caps = budget["perCellCaps"]
    per_call = budget["perCallTokens"]
    spent = budget["alreadySpent"]
    frame = manifest["frame"]
    live_tasks = sum(1 for tasks in frame["tasks"].values()
                     for task in tasks if not task.get("blocked"))
    # one cell = one (task, trial, model); live cells span both models because the simulator and
    # the judge run for both arms on the DS key
    live_cells_both_models = live_tasks * int(frame["trials"]) * len(frame["models"])
    plan = {}
    for pool, cap_key in (("ds", "ds"), ("gpt-sol", "gpt-sol")):
        facts = budget["pools"][pool]
        runs = facts["runs"]
        if pool == "ds":
            agent_req = runs["dsAgentCells"] * caps["agentRequests"]
            sim_req = runs["simulatorCells"] * caps["simulatorRequests"]
            judge_req = runs["judgeCells"] * caps["judgeRequests"]
            cells = agent_req + sim_req + judge_req
            # tokens scale with *requests*: a cell is a task x trial, and each role issues
            # several calls inside it
            tokens = (agent_req * (per_call["agentInput"] + per_call["agentOutput"])
                      + sim_req * (per_call["simulatorInput"] + per_call["simulatorOutput"])
                      + judge_req * (per_call["judgeInput"] + per_call["judgeOutput"]))
        else:
            cells = runs["gptAgentCells"] * caps["agentRequests"]
            tokens = cells * (per_call["agentInput"] + per_call["agentOutput"])
        if cells != facts["requests"]:
            raise FrameError(f"{pool}: the per-cell caps sum to {cells} requests, the manifest "
                             f"declares {facts['requests']}")
        if tokens != facts["tokensEstimated"]:
            raise FrameError(f"{pool}: the per-call assumptions sum to {tokens:,} tokens, the "
                             f"manifest declares {facts['tokensEstimated']:,}")
        left = HARD_CAPS[cap_key] - int(spent[cap_key])
        ceiling = int(facts["tokensCeiling"])
        if ceiling > left:
            raise FrameError(f"{pool}: ceiling {ceiling:,} exceeds the {left:,} left under the cap")
        if tokens > ceiling:
            raise FrameError(f"{pool}: estimated {tokens:,} exceeds its own ceiling {ceiling:,}")
        plan[pool] = {"requests": cells, "tokensEstimated": tokens, "tokensCeiling": ceiling,
                      "cap": HARD_CAPS[cap_key], "alreadySpent": int(spent[cap_key]),
                      "leftUnderCap": left, "runs": dict(runs),
                      "coversJudge": runs.get("judgeCells", 0) > 0}
    # the judge must be paid for by somebody, and it is the DS key
    if plan["ds"]["runs"].get("judgeCells", 0) != live_cells_both_models:
        raise FrameError(f"the DS pool counts {plan['ds']['runs'].get('judgeCells')} judge cells "
                         f"but {live_cells_both_models} live trials exist across both models; a "
                         "judge that runs on the DS key but is not in the DS pool is unaccounted "
                         "spend")
    if plan["ds"]["runs"].get("simulatorCells", 0) != live_cells_both_models:
        raise FrameError("the DS pool must count the simulator for every live cell of both "
                         "arms: the simulator is a DS call too")
    if plan["gpt-sol"]["runs"].get("judgeCells", 0):
        raise FrameError("the GPT pool cannot run judges: the judge model is on the DS key")
    return plan


def infra_halt(cells_by_model: dict, planned_per_model: int) -> dict:
    """Per-model infra share; a clean model never offsets a failing one."""
    decisions, halting = {}, []
    for model, facts in cells_by_model.items():
        failed = int(facts.get("infraFailed", 0))
        share = failed / planned_per_model if planned_per_model else 0.0
        halt = share > INFRA_HALT_SHARE
        decisions[model] = {"infraFailed": failed, "planned": planned_per_model,
                            "share": round(share, 6), "halt": halt}
        if halt:
            halting.append(model)
    return {"perModel": decisions, "haltingModels": halting, "stop": bool(halting)}


def certification(cell_records: dict) -> dict:
    """Per cell: which of the three roles were observed, and whether the cell may be billed.

    `cell_records` is `{cellId: {role: observedCallCount}}`. A cell is certified only when all
    three roles have at least one observed record; C1 showed the judge is the one that goes
    missing, so a cell with agent+simulator and no judge is `uncertified` even though its reward
    exists.
    """
    per_cell, certified, uncertified = {}, 0, []
    for cell, roles in cell_records.items():
        missing = [role for role in ("agent", "simulator", "judge")
                   if int(roles.get(role, 0)) < 1]
        ok = not missing
        per_cell[cell] = {"observed": dict(roles), "missing": missing, "certified": ok}
        if ok:
            certified += 1
        else:
            uncertified.append(cell)
    return {"cells": len(cell_records), "certified": certified,
            "uncertified": uncertified, "perCell": per_cell,
            "rule": "a cell is billed only when every declared role was observed; an uncertified "
                    "cell keeps its reward but not its cost"}


def judge_freshness(observed: dict, previous_ids: set | None = None) -> dict:
    """Was the judge actually called again, and is the call new?

    Three ways a "fresh" judge can be fake, and each is refused here:

    * **no call at all** — the task has no `communicate_info`, so the evaluator returns `[]` and
      makes no request (this is what C1 mistook for cached verdicts);
    * **the same request id as before** — the verdict was reused, not recomputed;
    * **a call with no usage** — a request happened but cannot be billed, so it certifies nothing.

    `observed` is `{cellId: {"requestIds": [...], "usages": [...], "role": ..., "taskId": ...}}`.
    """
    previous_ids = set(previous_ids or set())
    per_cell, fresh, not_fresh = {}, 0, []
    for cell, facts in observed.items():
        ids = [str(value) for value in facts.get("requestIds") or []]
        usages = list(facts.get("usages") or [])
        new_ids = [value for value in ids if value not in previous_ids]
        billed = [usage for usage in usages
                  if isinstance(usage, dict) and isinstance(usage.get("input"), int)
                  and isinstance(usage.get("output"), int)]
        reasons = []
        if facts.get("role") != "judge":
            reasons.append(f"role {facts.get('role')!r} is not judge")
        if not ids:
            reasons.append("no judge request observed (empty communicate_info makes no call)")
        elif not new_ids:
            reasons.append("every judge request id was already seen: a reused verdict is not fresh")
        if not billed:
            reasons.append("no usage on the judge call, so nothing is certified")
        if not facts.get("taskId"):
            reasons.append("the call is not bound to a task id")
        ok = not reasons
        per_cell[cell] = {"fresh": ok, "newRequestIds": new_ids, "reasons": reasons}
        if ok:
            fresh += 1
        else:
            not_fresh.append(cell)
    return {"cells": len(observed), "fresh": fresh, "notFresh": not_fresh,
            "perCell": per_cell,
            "rule": "a cell's judge is certified only by a new request id with usage, bound to "
                    "its task and trial; zero calls means uncertified, never fresh"}


def trials_metrics(trials_by_task: dict) -> dict:
    """pass@1 and pass^3 from the official reward of each trial — never the best trial."""
    if not trials_by_task:
        return {"tasks": 0}
    per_run, all_three = {}, 0
    for task, rewards in trials_by_task.items():
        if len(rewards) != 3:
            raise FrameError(f"{task}: {len(rewards)} trials, the frame declares 3")
        for index, reward in enumerate(rewards, start=1):
            per_run.setdefault(index, 0)
            per_run[index] += 1 if reward >= 1.0 else 0
        if all(reward >= 1.0 for reward in rewards):
            all_three += 1
    tasks = len(trials_by_task)
    return {"tasks": tasks,
            "passAt1ByRun": {f"trial{index}": round(count / tasks, 6)
                             for index, count in sorted(per_run.items())},
            "passAt1Mean": round(sum(per_run.values()) / (tasks * 3), 6),
            "passHat3": round(all_three / tasks, 6),
            "basedOn": "official evaluator reward per trial (>=1.0 = pass)",
            "never": "no best-of-three; passHat3 is the share of tasks passing all three trials"}


def verify_pack(manifest: dict, pack_root: Path | None = None) -> tuple:
    """`(ok, problems)` for the pack digests and the declared task ids."""
    problems = []
    import os
    # REPO_ROOT is worktrees/harness-4.5, so the project root is one level above `worktrees`.
    # a Path is always truthy, so the env var has to be tested before it is wrapped
    env_root = os.environ.get("TAU2_SRC")
    default_root = (Path(env_root) if env_root
                    else REPO_ROOT.parents[1] / ".venvs" / "bench-src" / "tau2-bench")
    root = pack_root or (default_root / "data" / "tau2" / "multilingual" / "zh")
    root = Path(root)
    if not root.is_dir():
        return False, [f"the pinned zh pack is not at {root}; ids and digests cannot be checked"]
    for domain, pinned in manifest["frame"]["packDigests"].items():
        path = root / pinned["file"]
        if not path.is_file():
            problems.append(f"{domain}: {pinned['file']} is missing")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != pinned["sha256"]:
            problems.append(f"{domain}: pack is {actual[:12]}…, pinned {pinned['sha256'][:12]}…")
            continue
        meta = json.loads(path.read_text(encoding="utf-8"))
        for task in manifest["frame"]["tasks"][domain]:
            if task["packId"] not in meta:
                problems.append(f"{domain}: {task['packId']} is not in the pack")
                continue
            canonical = meta[task["packId"]].get("canonical_task_id")
            if canonical != task["canonicalTaskId"]:
                problems.append(f"{domain}/{task['packId']}: canonical id is {canonical!r}, "
                                f"declared {task['canonicalTaskId']!r}")
    return (problems == []), problems


def plan(manifest: dict) -> dict:
    return {
        "laneId": manifest["laneId"], "status": manifest["status"],
        "scoreKind": manifest["scoreKind"],
        "official": manifest["official"],
        "frame": {"domains": manifest["frame"]["domains"],
                  "tasks": {domain: [task["packId"] for task in tasks]
                            for domain, tasks in manifest["frame"]["tasks"].items()},
                  "models": manifest["frame"]["models"],
                  "trials": manifest["frame"]["trials"],
                  "denominator": denominator(manifest)},
        "roles": manifest["roles"],
        "usageCapture": manifest["usageCapture"],
        "metrics": manifest["metrics"],
        "budget": pool_budget(manifest),
        "budgetRules": {"hardCaps": HARD_CAPS,
                        "infraHaltShare": INFRA_HALT_SHARE,
                        "wallClock": manifest["budget"]["wallClock"],
                        "stopRules": manifest["budget"]["stopRules"]},
        "checkpoint": manifest["checkpoint"],
        "failureTaxonomy": manifest["failureTaxonomy"],
        "notAuthorized": manifest["notAuthorized"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="C3 frame, budget and dry-run")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verify-ids", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = load()
        payload = plan(manifest)
        if args.verify_ids:
            ok, problems = verify_pack(manifest)
            payload["packProblems"] = problems
            if not ok:
                print(json.dumps(problems, ensure_ascii=False, indent=2))
                return 1
    except FrameError as error:
        print(f"c3-frame: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    frame = payload["frame"]
    print(f"{payload['laneId']}: {frame['denominator']['tasksPerModel']} tasks x "
          f"{frame['trials']} trials x {len(frame['models'])} models = "
          f"{frame['denominator']['bothModels']} cells "
          f"({frame['denominator']['perModel']}/model)")
    for domain, ids in frame["tasks"].items():
        print(f"  {domain}: {ids}")
    for pool, cost in payload["budget"].items():
        print(f"  pool {pool}: {cost['requests']} requests, estimated "
              f"{cost['tokensEstimated']:,}, ceiling {cost['tokensCeiling']:,} "
              f"(left under cap {cost['leftUnderCap']:,}); runs={cost['runs']}")
    print("metrics:", ", ".join(payload["metrics"]))
    print("not authorized:", "; ".join(payload["notAuthorized"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
