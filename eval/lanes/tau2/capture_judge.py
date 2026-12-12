"""Capture the τ² communicate judge's usage at the evaluation boundary.

The gap
-------
`capture_usage.py` reads the *task* run's `llm_debug` directory: that covers the agent and the
simulated user, and cannot cover the semantic communicate judge, which runs later, during
`tau2 evaluate-trajs`. So a τ² arm's judged reward has an unattributable bill.

Why a process boundary is a legitimate attribution
--------------------------------------------------
During a rescore, the only model calls that happen are the judge's: no agent, no simulator. So
"a completion observed inside the evaluation process" *is* the judge — that is an argument from
the call path, not from message order or from a guess about which model looks like a judge.

The tap
-------
LiteLLM's own callback interface (`CustomLogger.log_success_event`) sees every completion in
this process with its usage and response id. The callback records names and counts only: no
prompt, no completion text, no credential. A call that fails is recorded as `infra-failed` with
zero tokens, so a provider error cannot disappear from the accounting.

What it does not do
-------------------
It does not backfill the task phase. An arm whose agent/simulator usage was never captured stays
"task spend uncertified"; this module certifies only what it observed itself.

Exit codes: `0` every observed call was attributed and recorded; `1` the rescore failed or a
call could not be attributed; `2` could not run as asked.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: The pool every judge call is charged to, resolved from the arm's judge model via the
#: manifest's `tau2Models` bridge. Declared here so a missing pool fails loudly.
def judge_pool(manifest: dict, model: str | None) -> str | None:
    pools = manifest["c1"]["modelPools"]
    routing = manifest["c1"].get("tau2Models") or {}
    for lane_model, route in routing.items():
        if route == model and lane_model in pools:
            return pools[lane_model]
    return pools.get(model) if model in pools else None


class JudgeTap:
    """A LiteLLM callback that records judge calls as ledger entries.

    Deliberately narrow: it keeps the model, the pool, the request id, the three token counts,
    the latency and a status. It never keeps the prompt or the answer.
    """

    def __init__(self, manifest: dict, cell: str) -> None:
        self.manifest = manifest
        self.cell = cell
        self.entries: list = []
        self.unattributed: list = []

    # LiteLLM calls this on success; the signature is part of its public callback contract.
    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        model = kwargs.get("model") or getattr(response_obj, "model", None)
        usage = getattr(response_obj, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        input_tokens = getattr(usage, "prompt_tokens", None) if usage else None
        output_tokens = getattr(usage, "completion_tokens", None) if usage else None
        cached = getattr(details, "cached_tokens", None) if details else None
        pool = judge_pool(self.manifest, model)
        record = {
            "cell": self.cell,
            "role": "judge",
            "model": model,
            "pool": pool,
            "requestId": (getattr(response_obj, "id", None)
                          or kwargs.get("litellm_call_id")),
            "tokens": {"input": input_tokens if isinstance(input_tokens, int) else 0,
                       "output": output_tokens if isinstance(output_tokens, int) else 0,
                       "cached": cached if isinstance(cached, int) else 0},
            "latencySeconds": (round((end_time - start_time).total_seconds(), 3)
                               if start_time and end_time else None),
            "status": "scored" if isinstance(input_tokens, int) or isinstance(output_tokens, int)
                      else "infra-failed",
            "phase": "judge",
            "source": "litellm callback at the evaluation boundary",
        }
        if pool is None:
            self.unattributed.append(f"{model!r} has no declared pool")
            record["status"] = "infra-failed"
        self.entries.append(record)

    def log_failure_event(self, kwargs, response_obj, start_time, end_time):
        model = kwargs.get("model")
        self.entries.extend([{
            "cell": self.cell, "role": "judge", "model": model,
            "pool": judge_pool(self.manifest, model), "requestId": kwargs.get("litellm_call_id"),
            "tokens": {"input": 0, "output": 0, "cached": 0},
            "latencySeconds": (round((end_time - start_time).total_seconds(), 3)
                               if start_time and end_time else None),
            "status": "infra-failed", "phase": "judge",
            "source": "litellm callback at the evaluation boundary",
        }])


def rescore(paths, output_dir=None, fresh_tasks: bool = False, manifest_path=None,
            cell: str = "tau2-text-v1::0_zh_identity::rescore") -> dict:
    """Run τ²'s own `evaluate_trajs` with the tap installed; returns the captured ledger."""
    import litellm

    manifest = json.loads(Path(manifest_path or (HERE / "bench.json")).read_text(encoding="utf-8"))
    tap = JudgeTap(manifest, cell)
    previous = list(getattr(litellm, "callbacks", []) or [])
    litellm.callbacks = previous + [tap]
    started = time.monotonic()
    try:
        from tau2.scripts.evaluate_trajectories import evaluate_trajectories

        evaluate_trajectories(paths, output_dir, fresh_tasks=fresh_tasks)
    finally:
        litellm.callbacks = previous
    return {"cell": cell, "cells": len(paths), "wallClockSeconds": round(time.monotonic() - started, 2),
            "entries": tap.entries, "unattributed": tap.unattributed}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="τ² judge usage at the evaluation boundary")
    parser.add_argument("paths", nargs="+", help="results.json files to rescore")
    parser.add_argument("--manifest", default=str(HERE / "bench.json"))
    parser.add_argument("--cell", default="tau2-text-v1::0_zh_identity::rescore")
    parser.add_argument("--write", default=None)
    parser.add_argument("--fresh-tasks", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        payload = rescore(args.paths, fresh_tasks=args.fresh_tasks,
                          manifest_path=args.manifest, cell=args.cell)
    except Exception as error:  # noqa: BLE001 - a failed rescore is a fact to report
        print(f"judge-capture: rescore failed: {type(error).__name__}: {str(error)[:300]}",
              file=sys.stderr)
        return 1
    if args.write:
        Path(args.write).parent.mkdir(parents=True, exist_ok=True)
        Path(args.write).write_text(json.dumps({"laneId": "tau2-text-v1",
                                                "entries": payload["entries"]},
                                               ensure_ascii=False, indent=2) + "\n",
                                    encoding="utf-8")
    summary = {"cell": payload["cell"], "calls": len(payload["entries"]),
               "tokens": sum(e["tokens"]["input"] + e["tokens"]["output"]
                             for e in payload["entries"]),
               "byModel": {}, "unattributed": payload["unattributed"],
               "wallClockSeconds": payload["wallClockSeconds"]}
    for entry in payload["entries"]:
        bucket = summary["byModel"].setdefault(entry["model"], {"calls": 0, "tokens": 0,
                                                               "pool": entry["pool"]})
        bucket["calls"] += 1
        bucket["tokens"] += entry["tokens"]["input"] + entry["tokens"]["output"]
    print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json
          else f"{payload['cell']}: {summary['calls']} judge call(s), {summary['tokens']} tokens")
    return 0 if not payload["unattributed"] else 1


if __name__ == "__main__":
    sys.exit(main())
