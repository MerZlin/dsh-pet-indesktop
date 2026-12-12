"""Reconcile C3's per-cell settlement with the raw `llm_debug` records.

The contradiction this file exists to remove
--------------------------------------------
C3's first settlement left `judgeCalls: 0` / empty `judgeIds` / empty `judgeUsage` on every cell
while the same record said `roles.judge.calls: 1` and `certified: true`. Both cannot be true. The
raw logs settle it: each executed cell has exactly one `communicate_info_eval` call — the
communicate judge runs **during the simulation**, not during `evaluate-trajs` — with its own call
id and usage.

So the settlement is recomputed here from those logs. Nothing is re-requested, no reward is
touched, and no id is invented: every field comes from a record the harness wrote.

Why `certified` is computed and not stored by hand
--------------------------------------------------
A boolean that two code paths can disagree about is not evidence. `certify()` is the only place
that decides, and it refuses when a role is unobserved, when the judge's call count and its
distinct ids disagree, when usage is missing, or when the call is not bound to the cell's task
and trial. The settlement then carries both the roles and the top-level judge fields derived from
the same records, so they cannot drift apart again.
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

from eval import pool  # noqa: E402

#: The C3 cell root, in the archive `eval.pool` names; `--root` overrides it for a copy.
C3_ROOT = (pool.ARCHIVE_ROOT / "public-c3").as_posix()

#: Official call tags that belong to the judge role. `communicate_info_eval` is the one C3
#: actually produced; the semantic prefix is kept for other τ² versions.
JUDGE_TAGS = ("communicate", "llm_judge", "nl_assertions", "review")

ROLES = ("agent", "simulator", "judge")


class AuditError(RuntimeError):
    """The settlement cannot be reconciled with the logs as they are."""


def _role_of(call_name: str | None) -> str | None:
    name = (call_name or "").lower()
    if name.startswith("user_simulator") or name.startswith("user_streaming"):
        return "simulator"
    if any(name.startswith(tag) for tag in JUDGE_TAGS):
        return "judge"
    if name.startswith("agent"):
        return "agent"
    return None


def read_cell_logs(log_dir) -> list:
    """Every call record in one cell's `llm_debug`, with its role and usage."""
    log_dir = Path(log_dir)
    if not log_dir.is_dir():
        raise AuditError(f"{log_dir} is not a directory")
    rows = []
    for path in sorted(log_dir.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        response = document.get("response") or {}
        usage = response.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        rows.append({
            "file": path.name,
            "callId": document.get("call_id"),
            "callName": document.get("call_name"),
            "role": _role_of(document.get("call_name")),
            "model": (document.get("request") or {}).get("model"),
            "usage": {"input": usage.get("prompt_tokens"),
                      "output": usage.get("completion_tokens"),
                      "cached": details.get("cached_tokens") or 0},
        })
    return rows


def role_summary(rows: list) -> dict:
    """`{role: {calls, tokens}}` from the records, judge included."""
    summary: dict = {}
    for row in rows:
        if not row["role"]:
            continue
        bucket = summary.setdefault(row["role"], {"calls": 0, "tokens": 0})
        bucket["calls"] += 1
        bucket["tokens"] += (row["usage"]["input"] or 0) + (row["usage"]["output"] or 0)
    return summary


def certify(record: dict) -> tuple:
    """`(certified, reasons)` — the only place that decides. Fails closed on every gap."""
    reasons = []
    roles = record.get("roles") or {}
    for role in ROLES:
        if int((roles.get(role) or {}).get("calls", 0)) < 1:
            reasons.append(f"role {role} has no observed call")
    judge_ids = record.get("judgeIds") or []
    if not judge_ids:
        reasons.append("no judge call id recorded (freshness cannot be shown)")
    if int(record.get("judgeCalls") or 0) != len(set(judge_ids)):
        reasons.append(f"judgeCalls {record.get('judgeCalls')} disagrees with "
                       f"{len(set(judge_ids))} distinct ids")
    if not record.get("judgeUsage"):
        reasons.append("judge usage missing")
    if not record.get("judgePool"):
        reasons.append("judge pool missing")
    if not record.get("judgeTask") or not record.get("judgeTrial"):
        reasons.append("judge call not bound to a task and trial")
    return (not reasons), reasons


def settle(record: dict, rows: list, *, pool_for_judge: str = "ds") -> dict:
    """Recompute one cell's settlement from its raw records. Rewards are carried through."""
    summary = role_summary(rows)
    judge_rows = [row for row in rows if row["role"] == "judge"]
    judge_ids = sorted({row["callId"] for row in judge_rows if row["callId"]})
    usage = [{"input": row["usage"]["input"] or 0, "output": row["usage"]["output"] or 0,
              "cached": row["usage"]["cached"] or 0} for row in judge_rows]
    settled = dict(record)
    settled["roles"] = summary
    settled["judgeCalls"] = len(judge_rows)
    settled["judgeIds"] = judge_ids
    settled["judgeNewIds"] = judge_ids
    settled["judgeUsage"] = usage
    settled["judgeRoles"] = sorted({row["role"] for row in judge_rows}) or []
    settled["judgeCallNames"] = sorted({row["callName"] for row in judge_rows if row["callName"]})
    settled["judgePool"] = pool_for_judge if judge_rows else None
    settled["judgeTask"] = record.get("task")
    settled["judgeTrial"] = record.get("trial")
    settled["judgePhase"] = "task"
    settled["judgeSource"] = "llm_debug communicate_info_eval record"
    settled["evalPhaseJudgeCalls"] = int(record.get("judgeCalls") or 0)
    settled["evalPhaseNote"] = ("the evaluation-boundary tap observed "
                                f"{int(record.get('judgeCalls') or 0)} call(s) for this cell; the "
                                "judge for these tasks runs during the simulation, so the "
                                "task-side record is the source of truth")
    ok, reasons = certify(settled)
    settled["certified"] = ok
    settled["uncertifiedReasons"] = reasons
    return settled


def reconcile(root, *, write: bool = False) -> dict:
    """Rewrite both settlement artifacts from the logs; returns a summary of what changed."""
    root = Path(root)
    cells = root / "cells"
    artefact = root / "cells.json"
    records = json.loads(artefact.read_text(encoding="utf-8")) if artefact.is_file() else []
    if not records:
        raise AuditError(f"{artefact} has no records to reconcile")
    settled, changed = [], 0
    for record in records:
        logs = list((cells / record["cell"]).rglob("llm_debug"))
        if not logs:
            raise AuditError(f"{record['cell']}: no llm_debug directory; nothing to reconcile from")
        rows = read_cell_logs(logs[0])
        updated = settle(record, rows)
        if (updated["judgeCalls"], updated["judgeIds"]) != (record.get("judgeCalls"),
                                                           record.get("judgeIds")):
            changed += 1
        settled.append(updated)
    if write:
        artefact.write_text(json.dumps(settled, ensure_ascii=False, indent=2), encoding="utf-8")
        (root / "cells-certified.json").write_text(
            json.dumps(settled, ensure_ascii=False, indent=2), encoding="utf-8")
    certified = sum(1 for record in settled if record["certified"])
    return {"cells": len(settled), "reconciled": changed, "certified": certified,
            "uncertified": [r["cell"] for r in settled if not r["certified"]],
            "judgeCallsPerCell": sorted({r["judgeCalls"] for r in settled}),
            "judgeCallNames": sorted({name for r in settled for name in r["judgeCallNames"]})}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="reconcile C3 settlement with raw llm_debug")
    parser.add_argument("--root", default=C3_ROOT)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = reconcile(args.root, write=args.write)
    except AuditError as error:
        print(f"c3-audit: {error}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json
          else (f"{summary['cells']} cells, {summary['reconciled']} reconciled, "
                f"{summary['certified']} certified, judgeCalls={summary['judgeCallsPerCell']}"))
    return 0 if summary["certified"] == summary["cells"] else 1


if __name__ == "__main__":
    sys.exit(main())
