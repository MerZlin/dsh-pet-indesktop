"""Turn τ²'s own verbose LLM logs into a per-role ledger, or refuse.

Why not the results file
------------------------
`results.json` carries per-message usage but no role: the agent's turns, the simulated user's
turns and the semantic judge's call all look like "some model was called". τ²'s text path never
aggregates usage into `agent_usage` (that field is filled by the voice orchestrator only), so
`agent_cost` comes back null. Astra's gate is right: a ledger built by guessing which message
belongs to which role is not evidence.

What is evidence
----------------
τ² writes one JSON per model call when run with `--verbose-logs`:
`<task_log_dir>/llm_debug/<ts>_<call_name>_<call_id>.json`, holding `call_name`, the request
and the response — including `usage` and `cost`. `call_name` is the harness's own tag for *why*
the call was made, so attribution comes from τ² rather than from message order.

Rules are prefixes of those official tags (`ROLE_RULES`). An unrecognised tag is **not** mapped
to the nearest guess: it fails closed, because one misattributed role quietly moves spend into
another role's pool and nothing downstream can tell.

Exit codes: `0` every record mapped and every declared role present; `1` a record is unmapped
or a role is missing (the arm cannot be certified); `2` could not run as asked.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: Official `call_name` prefixes → the role that is billed. Ordered: first match wins.
ROLE_RULES = (
    ("user_simulator", "simulator"),
    ("user_streaming", "simulator"),
    ("llm_judge", "judge"),
    ("nl_assertions", "judge"),
    ("communicate", "judge"),
    ("review", "judge"),
    ("agent", "agent"),
)


class CaptureError(RuntimeError):
    """The logs cannot be turned into a certified ledger."""


def role_of(call_name: str | None) -> str | None:
    """The billed role for one official call tag, or None when it is not recognised."""
    if not call_name:
        return None
    lowered = call_name.lower()
    for prefix, role in ROLE_RULES:
        if lowered.startswith(prefix):
            return role
    return None


def usage_of(response: dict) -> dict:
    """`{input, output, cached}` from a response block, tolerating a missing usage."""
    usage = (response or {}).get("usage") or {}
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    details = usage.get("prompt_tokens_details") or {}
    return {"input": prompt if isinstance(prompt, int) else 0,
            "output": completion if isinstance(completion, int) else 0,
            "cached": details.get("cached_tokens") if isinstance(
                details.get("cached_tokens"), int) else 0,
            "present": isinstance(prompt, int) or isinstance(completion, int)}


def read_logs(log_dir) -> list:
    """Every parsed call record under a τ² `llm_debug` directory."""
    log_dir = Path(log_dir)
    if not log_dir.is_dir():
        raise CaptureError(f"{log_dir} is not a directory; run τ² with --verbose-logs and "
                           "--llm-log-mode all")
    records = []
    for path in sorted(log_dir.glob("*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CaptureError(f"{path.name} is not readable JSON ({type(error).__name__})") \
                from None
        response = document.get("response") or {}
        records.append({
            "file": path.name,
            "callName": document.get("call_name"),
            "callId": document.get("call_id"),
            "timestamp": document.get("timestamp"),
            "model": (document.get("request") or {}).get("model"),
            "usage": usage_of(response),
            "cost": response.get("cost"),
        })
    return records


def pool_lookup(manifest: dict) -> dict:
    """`{routing string: pool}` — the logs record the routing string, the manifest the lane id.

    `c1.tau2Models` is the declared bridge between the two, so the pool is read from the
    manifest rather than pattern-matched out of the model string.
    """
    pools = manifest["c1"]["modelPools"]
    routing = manifest["c1"].get("tau2Models") or {}
    lookup = {route: pools[lane] for lane, route in routing.items() if lane in pools}
    lookup.update({lane: pools[lane] for lane in pools})
    return lookup


def ledger_entries(records, manifest: dict, *, cell: str, model_pools=None) -> tuple:
    """`(entries, problems)` — one ledger entry per call, roles from the official tags."""
    model_pools = model_pools or pool_lookup(manifest)
    entries, problems = [], []
    declared = set(manifest["c1"]["roles"])
    for record in records:
        role = role_of(record["callName"])
        if role is None:
            problems.append(f"{record['file']}: call_name {record['callName']!r} is not a "
                            "recognised role tag; attribution would be a guess")
            continue
        model = record["model"]
        pool = model_pools.get(model)
        if pool is None:
            problems.append(f"{record['file']}: model {model!r} has no declared pool")
            continue
        usage = record["usage"]
        entries.append({
            "cell": cell,
            "role": role,
            "pool": pool,
            "model": model,
            "status": "scored" if usage["present"] else "infra-failed",
            "tokens": {"input": usage["input"], "output": usage["output"],
                       "cached": usage["cached"]},
            "requestId": record["callId"],
            "phase": "test",
            "source": "tau2 llm_debug log",
        })
    roles_seen = {entry["role"] for entry in entries}
    for role in sorted(declared - roles_seen):
        problems.append(f"declared role {role!r} has no captured call; the arm cannot be certified")
    return entries, problems


def summary(records, entries) -> dict:
    """Per role: calls, tokens, and whether usage was present on every call."""
    per_role: dict = {}
    for entry in entries:
        bucket = per_role.setdefault(entry["role"], {"calls": 0, "input": 0, "output": 0,
                                                     "cached": 0, "pools": set(),
                                                     "missingUsage": 0})
        bucket["calls"] += 1
        bucket["input"] += entry["tokens"]["input"]
        bucket["output"] += entry["tokens"]["output"]
        bucket["cached"] += entry["tokens"]["cached"]
        bucket["pools"].add(entry["pool"])
        if entry["status"] != "scored":
            bucket["missingUsage"] += 1
    for bucket in per_role.values():
        bucket["pools"] = sorted(bucket["pools"])
        bucket["tokens"] = bucket["input"] + bucket["output"]
    return {"calls": len(records), "perRole": per_role,
            "totalTokens": sum(entry["tokens"]["input"] + entry["tokens"]["output"]
                               for entry in entries),
            "unmapped": sum(1 for record in records if role_of(record["callName"]) is None)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="τ² per-role usage from its own verbose logs")
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--manifest", default=str(HERE / "bench.json"))
    parser.add_argument("--cell", default="tau2-text-v1::0_zh_identity")
    parser.add_argument("--write", default=None, help="write the ledger entries here")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        records = read_logs(args.log_dir)
        entries, problems = ledger_entries(records, manifest, cell=args.cell)
        payload = summary(records, entries) | {"cell": args.cell, "problems": problems,
                                              "entries": entries}
        if args.write:
            Path(args.write).parent.mkdir(parents=True, exist_ok=True)
            Path(args.write).write_text(json.dumps({"laneId": manifest["laneId"],
                                                    "entries": entries},
                                                   ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
    except (CaptureError, OSError, ValueError, KeyError) as error:
        print(f"tau2-capture: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({k: v for k, v in payload.items() if k != "entries"},
                         ensure_ascii=False, indent=2))
    else:
        print(f"{payload['cell']}: {payload['calls']} call(s), "
              f"{payload['totalTokens']} tokens, unmapped {payload['unmapped']}")
        for role, bucket in sorted(payload["perRole"].items()):
            print(f"  {role:9} calls={bucket['calls']:3} in={bucket['input']:6} "
                  f"out={bucket['output']:5} cached={bucket['cached']:6} "
                  f"pools={bucket['pools']}")
    for problem in problems:
        print(f"tau2-capture: {problem}", file=sys.stderr)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
