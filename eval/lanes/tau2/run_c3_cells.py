"""C3's 12 airline cells: run, force a fresh judge per cell, and record what was observed.

One process, launched through nested `provider_env.py` calls so both pool keys exist only in
this child's environment. For each (task, trial, agent model) cell it:

1. runs the **official** τ² runner with the three roles pinned (`--agent-llm`, `--user-llm`,
   `--communicate-judge`) and `--verbose-logs`, into the cell's own directory — that directory is
   the checkpoint, so a stopped C3 resumes per task/trial without re-spending a finished cell;
2. rescoring the cell's trajectory with the official `evaluate_trajs` **in place** (no verdict is
   edited, no cache is bypassed by hand) while a LiteLLM callback watches the evaluation process;
3. records the judge calls it actually saw: request id, usage, role, and the task/trial they
   belong to. A cell whose judge produced no **new** request is reported `uncertified` — its
   reward stands, its cost does not.

The retail tasks are not touched: their judge model is hardcoded outside both pools.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[2]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[2]))

from eval import pool  # noqa: E402

ROOT = pool.ARCHIVE_ROOT / "public-c3"
REPO = pool.REPO_ROOT
BENCH = pool.FAMILY_ROOT / ".venvs" / "bench" / "Scripts"
TAU2 = BENCH / "tau2.exe"
PY = BENCH / "python.exe"
TASKS = ["3_zh_identity", "7_zh_identity"]
ARMS = {"ds": "deepseek/deepseek-flash", "gpt": "openai/gpt-6.2-sol"}
JUDGE = "deepseek/deepseek-flash"
SIM = "deepseek/deepseek-flash"
TRIALS = 3


def run_cell(arm: str, task: str, trial: int) -> dict:
    """One official τ² run for one (arm, task, trial)."""
    cell = ROOT / "cells" / f"{arm}_{task}_t{trial}"
    cell.mkdir(parents=True, exist_ok=True)
    argv = [str(TAU2), "run", "--benchmark", "none", "--domain", "airline",
            "--language", "zh", "--task-ids", task, "--num-trials", "1",
            "--agent-llm", ARMS[arm], "--user-llm", SIM,
            "--communicate-judge", json.dumps({"model": JUDGE}, separators=(",", ":")),
            "--max-concurrency", "1", "--timeout", "300",
            "--verbose-logs", "--llm-log-mode", "all", "--save-to", str(cell / "run")]
    started = time.monotonic()
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=3600,
                          cwd=str(pool.FAMILY_ROOT / ".venvs" / "bench-src" / "tau2-bench"))
    (cell / "run-stdout.txt").write_text(proc.stdout or "", encoding="utf-8")
    (cell / "run-stderr.txt").write_text(proc.stderr or "", encoding="utf-8")
    results = cell / "run" / "results.json"
    record = {"arm": arm, "task": task, "trial": trial, "cell": cell.name,
              "exit": proc.returncode, "seconds": round(time.monotonic() - started, 1),
              "results": str(results) if results.is_file() else None}
    if results.is_file():
        document = json.loads(results.read_text(encoding="utf-8"))
        simulations = document.get("simulations") or []
        record["simulations"] = len(simulations)
        if simulations:
            info = simulations[0].get("reward_info") or {}
            record["reward"] = info.get("reward")
            record["breakdown"] = info.get("reward_breakdown")
            record["termination"] = simulations[0].get("termination_reason")
    return record


def settle_from_logs(record: dict) -> dict:
    """Recompute the cell's role/judge summary from its own `llm_debug`.

    The judge for these tasks runs **during the simulation** (`communicate_info_eval`), so the
    authoritative record is the task-phase log, not the evaluation tap. `c3_audit.settle` owns the
    rule and `certify()` owns the boolean, so a later edit cannot make the settlement disagree
    with itself the way C3's first pass did.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "c3_audit", REPO / "eval" / "lanes" / "tau2" / "c3_audit.py")
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    logs = list((ROOT / "cells" / record["cell"]).rglob("llm_debug"))
    if not logs:
        record["certified"] = False
        record["uncertifiedReasons"] = ["no llm_debug directory"]
        return record
    return audit.settle(record, audit.read_cell_logs(logs[0]))


def rescore_with_tap(record: dict, previous_ids: set) -> dict:
    """Rescore the cell with the official evaluator while a callback watches the judge."""
    sys.path.insert(0, str(REPO))
    spec_path = REPO / "eval" / "lanes" / "tau2" / "capture_judge.py"
    import importlib.util
    spec = importlib.util.spec_from_file_location("capture_judge", spec_path)
    capture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(capture)
    out = capture.rescore([record["results"]],
                          manifest_path=str(REPO / "eval" / "lanes" / "tau2" / "bench.json"),
                          cell=f"airline::{record['task']}::{record['arm']}::t{record['trial']}")
    entries = out["entries"]
    ids = [entry.get("requestId") for entry in entries if entry.get("requestId")]
    record["judgeCalls"] = len(entries)
    record["judgeIds"] = ids
    record["judgeNewIds"] = [value for value in ids if value not in previous_ids]
    record["judgeUsage"] = [entry.get("tokens") for entry in entries]
    record["judgeRoles"] = sorted({entry.get("role") for entry in entries})
    record["judgeUnattributed"] = out.get("unattributed") or []
    return record


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    ledger_path = ROOT / "cells.json"
    done = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.is_file() else []
    have = {(row["arm"], row["task"], row["trial"]) for row in done}
    previous_ids = {value for row in done for value in row.get("judgeIds") or []}
    for arm in ARMS:
        for task in TASKS:
            for trial in range(1, TRIALS + 1):
                if (arm, task, trial) in have:
                    print(f"skip {arm} {task} t{trial} (already recorded)")
                    continue
                print(f"== {arm} {task} t{trial}", flush=True)
                record = run_cell(arm, task, trial)
                if record.get("results"):
                    try:
                        # the evaluation-boundary tap is kept as a **fallback observation**; for
                        # these tasks it records 0 calls because the judge already ran in-sim
                        record = rescore_with_tap(record, previous_ids)
                    except Exception as error:  # noqa: BLE001
                        record["judgeError"] = f"{type(error).__name__}: {error}"
                # the task-phase record is the source of truth for roles and the judge summary
                record = settle_from_logs(record)
                previous_ids.update(record.get("judgeIds") or [])
                done.append(record)
                ledger_path.write_text(json.dumps(done, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
                print(f"   reward={record.get('reward')} judgeCalls={record.get('judgeCalls')} "
                      f"exit={record['exit']} {record['seconds']}s", flush=True)
    print("c3-cells-done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
