"""The τ² C1 plan: two arms, three billed roles, one frozen task.

Why this file exists
--------------------
C0's τ² section had a placeholder where a task id belonged (`<frozen id>`) and set
`--user-llm` to the arm's own model. Both are invisible in a report and expensive in reality:

* an id resolved at execution time is a denominator resolved after the run;
* a simulator that nobody named is still a model being called on the same account, and τ²'s
  shipped defaults (`gpt-4.1-2025-04-14` for the user, `gpt-5.5` for the semantic communicate
  judge) are outside both of this project's token pools. Leaving them in place would spend on
  models no ceiling covers — which is precisely the shape of bill that never appears in a
  report.

So the plan is computed, printed, and assertable: two arms, each with an agent, a simulator
and a judge, each role carrying the model it will call and the pool its tokens are charged to.
When two roles share a credential they are still three ledger roles; the merge happens under
one cap and is stated, not implied.

What this file does **not** do: prove the model strings reach the intended endpoint. That is a
C1 first-call observation — `--dry-run` validates that a model string parses, nothing more, and
the difference is written down rather than assumed away.

Exit codes: `0` planned, `1` the plan contradicts the manifest, `2` could not run as asked.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: The roles a τ² run bills, in the order a report should show them.
ROLES = ("agent", "simulator", "judge")


class LaneError(RuntimeError):
    """The lane's own files cannot be used as written. Never a verdict about a model."""


def load(lane_dir: Path = HERE) -> dict:
    return json.loads((lane_dir / "bench.json").read_text(encoding="utf-8"))


def _tau2_model(manifest: dict, model: str) -> str:
    """The litellm routing string for a model id. The id carries the pool; this is what runs."""
    table = manifest["c1"].get("tau2Models") or {}
    if model not in table:
        raise LaneError(f"model {model!r} has no tau2Models entry; the CLI would be handed a "
                        "profile id that no provider recognises")
    return table[model]


def _pool(manifest: dict, model: str) -> str:
    pools = manifest["c1"]["modelPools"]
    if model not in pools:
        raise LaneError(f"model {model!r} has no pool in c1.modelPools; a role billed to no "
                        "ceiling is a role nobody accounted for")
    pool = pools[model]
    if pool not in manifest["budgets"]:
        raise LaneError(f"model {model!r} is charged to pool {pool!r}, which the lane does "
                        f"not declare in budgets ({sorted(manifest['budgets'])})")
    return pool


def roles(manifest: dict) -> dict:
    """Every billed role with its model, its pool and the flag that sets it.

    The agent is per-arm, so its model here is the baseline arm's — a role table needs one
    value, and that one is the arm C1 runs first. `plan()` carries the per-arm truth.
    """
    declared = manifest["c1"]["roles"]
    resolved = {}
    for name in ROLES:
        if name not in declared:
            raise LaneError(f"c1.roles does not declare {name!r}; a τ² run bills all three")
        role = dict(declared[name])
        model = manifest["c1"]["models"]["agentBaseline"] if name == "agent" else role["model"]
        resolved[name] = {"model": model, "pool": _pool(manifest, model),
                          "flag": role["flag"], "tau2Model": _tau2_model(manifest, model),
                          "replacesDefault": role.get("replacesDefault")}
    return resolved


def _executable() -> str:
    """The `tau2` binary for this machine, or the bare name if the lane venv is not on PATH.

    Resolving it here rather than in a shell means an emitted command can be executed as a
    list without a PATH being set up around it — and a path that could not be resolved says
    so instead of silently picking whatever `tau2` happens to be first.
    """
    return os.environ.get("TAU2_BIN") or shutil.which("tau2") or "tau2"


def _arm(manifest: dict, name: str) -> dict:
    c1 = manifest["c1"]
    model = c1["models"][name]
    pool = _pool(manifest, model)
    table = roles(manifest)
    sim, judge = table["simulator"], table["judge"]
    frozen = c1["frozenTask"]["taskId"]
    command = [
        _executable(), "run", "--benchmark", "none",
        "--domain", c1["domain"], "--language", c1["language"],
        "--task-ids", frozen, "--num-trials", str(c1["trials"]),
        "--agent-llm", _tau2_model(manifest, model), "--user-llm", sim["tau2Model"],
        "--communicate-judge", json.dumps({"model": judge["tau2Model"]},
                                          separators=(",", ":")),
        "--save-to", name, "--dry-run",
    ]
    return {
        "arm": name,
        "agentModel": model,
        "agentTau2Model": _tau2_model(manifest, model),
        "agentPool": pool,
        "simulatorModel": sim["model"],
        "simulatorPool": sim["pool"],
        "judgeModel": judge["model"],
        "judgePool": judge["pool"],
        "ledgerRoles": list(ROLES),
        "command": command,
    }


def plan(manifest: dict) -> dict:
    """The whole C1 configuration: two arms, three roles each, one frozen task."""
    c1 = manifest["c1"]
    arms = [_arm(manifest, name) for name in ("agentBaseline", "agentCandidate")]
    cells = len(arms) * int(c1["trials"])
    if cells != c1["plannedCells"]:
        raise LaneError(
            f"{cells} arm-runs against c1.plannedCells={c1['plannedCells']}; the runner and "
            "the denominator must be the same promise")
    table = roles(manifest)
    return {
        "laneId": manifest["laneId"],
        "scoreKind": manifest["scoreKind"],
        "task": {"taskId": c1["frozenTask"]["taskId"],
                 "domain": c1["domain"], "language": c1["language"],
                 "subsetSha256": c1["frozenTask"]["subsetSha256"],
                 "taskDocumentSha256": c1["frozenTask"]["taskDocumentSha256"]},
        "cells": cells,
        "roles": table,
        "arms": arms,
        "sharedKeyRoles": list(c1.get("sharedKeyRoles") or []),
        "notBilled": dict(c1.get("notBilled") or {}),
        "budgets": dict(manifest["budgets"]),
        "cellsAre": c1.get("cellsAre"),
    }


def validate(manifest: dict) -> list:
    """Everything that would make this plan a different experiment, as a list."""
    problems = []
    c1 = manifest["c1"]
    if not c1.get("frozenTask", {}).get("taskId"):
        problems.append("c1.frozenTask.taskId is missing: a placeholder is not a frozen task")
    if not c1.get("frozenTask", {}).get("taskDocumentSha256"):
        problems.append("c1.frozenTask.taskDocumentSha256 is missing")
    if c1.get("language") != "zh":
        problems.append(f"c1.language is {c1.get('language')!r}; this lane exists for the "
                        "Chinese cells")
    for name, role in (c1.get("roles") or {}).items():
        if not role.get("flag"):
            problems.append(f"role {name} names no flag")
        if name in ("simulator", "judge") and not role.get("tau2Model"):
            problems.append(f"role {name} has no tau2Model: the official CLI needs a routing "
                            "string, and the ledger model id is not one")
        if name in ("simulator", "judge") and not role.get("replacesDefault"):
            problems.append(f"role {name} does not say which shipped default it replaces")
    if (c1.get("notBilled") or {}).get("autoReview") is not False:
        problems.append("--auto-review must stay off: its default review model is outside "
                        "both pools")
    for arm in plan(manifest)["arms"]:
        for role in ROLES:
            if arm.get(f"{role}Pool") not in manifest["budgets"]:
                problems.append(f"{arm['arm']}.{role} is charged to an undeclared pool")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="τ² C1 arms, roles and pools; no request")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true", help="fail on a contradictory plan")
    args = parser.parse_args(argv)
    try:
        manifest = load()
        payload = plan(manifest)
    except (LaneError, OSError, ValueError) as error:
        print(f"tau2-c1: {error}", file=sys.stderr)
        return 2

    if args.check:
        problems = validate(manifest)
        for problem in problems:
            print(f"tau2-c1: {problem}", file=sys.stderr)
        if problems:
            return 1

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        task = payload["task"]
        print(f"{payload['laneId']}: {payload['cells']} cell(s) over task "
              f"{task['taskId']!r} ({task['domain']}/{task['language']}), "
              f"scoreKind {payload['scoreKind']!r}")
        for arm in payload["arms"]:
            print(f"  {arm['arm']}: agent {arm['agentModel']} [{arm['agentPool']}], "
                  f"simulator {arm['simulatorModel']} [{arm['simulatorPool']}], "
                  f"judge {arm['judgeModel']} [{arm['judgePool']}]")
        for shared in payload["sharedKeyRoles"]:
            print(f"  shared key: {'+'.join(shared['roles'])} under {shared['pool']}")
        print(f"  not billed: autoReview={payload['notBilled'].get('autoReview')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
