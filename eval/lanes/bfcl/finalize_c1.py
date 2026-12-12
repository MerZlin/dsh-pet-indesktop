"""One-shot finalisation after the bounded GPT resume ends: evaluate, gate, ledger.

Run through `provider_env.py` so the credential exists only in this child process. The
evaluate step needs the model registered (BFCL resolves `--model` through its catalog) and the
lane's credential mapping applied, exactly as generation did.

It prints three JSON documents separated by markers so the caller can read them apart:
`EVALUATE`, `GATE`, `LEDGER`. Nothing here writes a score or edits a result.
"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")

from eval import pool  # noqa: E402

#: This lane's own archive subdirectory. The archive is `eval.pool`'s fact, not one machine's
#: checkout: a literal here described the one box the cells were first recorded on.
ROOT = (pool.ARCHIVE_ROOT / "public-c1" / "bfcl").as_posix()
CATEGORIES = ["simple_python", "multiple", "parallel",
              "multi_turn_base", "multi_turn_miss_func", "memory_kv"]

from eval.lanes.bfcl import execute_c1 as E  # noqa: E402

# Both models are registered: BFCL's leaderboard step looks each existing model directory up in
# its catalog, so a DS directory without a registration aborts the run *after* scoring. Only the
# GPT credential is mapped — registering a model builds no client.
E.register(["gpt-6.2-sol", "ds/deepseek-flash"])
E.map_child_environment("gpt-6.2-sol")

from bfcl_eval.eval_checker.eval_runner import main as evaluate  # noqa: E402

print("=== EVALUATE ===")
evaluate([E.REGISTRY["gpt-6.2-sol"]], CATEGORIES, None, None, partial_eval=True)

from eval.lanes.bfcl import run_c1 as R  # noqa: E402

ok, detail = R.verify_scoring(ROOT)
print("=== GATE ===")
print(json.dumps({"ok": ok, "gateKind": detail["gateKind"],
                  "observedScoredTotal": detail["observedScoredTotal"],
                  "perModel": {model: {"ok": entry["ok"], "scoredTotal": entry["scoredTotal"],
                                       "missing": entry["missing"],
                                       "categoryTotals": entry["categoryTotals"],
                                       "problems": entry["problems"]}
                               for model, entry in detail["perModel"].items()},
                  "problems": detail["problems"],
                  "prerequisiteScoreFiles": detail["prerequisiteScoreFiles"]},
                 ensure_ascii=False, indent=2))

from eval.lanes.bfcl import cell_ledger as L  # noqa: E402

manifest = json.loads((R.LANE / "bench.json").read_text(encoding="utf-8"))
resolved = json.loads((R.LANE / "resolved-ids.json").read_text(encoding="utf-8"))
from pathlib import Path  # noqa: E402

cells = {}
for model in manifest["c1"]["models"]:
    cells.update(L.cells_for_model(manifest, resolved, Path(ROOT) / "score", model, []))
counts = {status: sum(1 for cell in cells.values() if cell["status"] == status)
          for status in (L.SCORED, L.TASK_FAILED, L.INFRA_FAILED, L.BLOCKED)}
planned = int(manifest["c1"]["plannedCells"])
print("=== LEDGER ===")
print(json.dumps({"planned": planned, "counts": counts,
                  "infraShare": counts[L.INFRA_FAILED] / planned,
                  "halt": (counts[L.INFRA_FAILED] / planned) > L.INFRA_HALT_SHARE},
                 ensure_ascii=False, indent=2))
