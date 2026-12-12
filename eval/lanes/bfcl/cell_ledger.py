"""Per-cell outcome ledger for the BFCL frame, and the infra share that follows from it.

Why cells rather than categories
--------------------------------
A category score says "1 of 3 passed"; it does not say what happened to the other two, and the
difference matters: a wrong answer is a **task** result, a provider error is an **infra**
failure, and a cell nobody ran is **blocked**. Astra's rule is that these three may never be
folded together, and that a zero-token setup attempt still has to appear — a failure that spent
nothing is not a failure that did not happen.

How each cell is classified, from official artefacts only
--------------------------------------------------------
* `scored` — the entry is in the category's denominator and is not listed as a failure;
* `task-failed` — the entry appears as a row in the official score file (BFCL writes rows only
  for entries that did not pass);
* `blocked` — the category's score file is absent for that model (nothing was run or the run
  was stopped before it produced a score);
* `infra-failed` — declared by the operator for calls that failed after a request was sent
  (`--infra` entries), each with the model and the reason.

`infraShare` is infra failures over the **planned** denominator, so it can never be lowered by
leaving cells unrun. A share above the halt threshold stops the batch.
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

SCORED, TASK_FAILED, INFRA_FAILED, BLOCKED = (
    "scored", "task-failed", "infra-failed", "blocked")

#: Above this share of infra failures the batch is measuring the machine, not the model.
INFRA_HALT_SHARE = 0.10


class LedgerError(RuntimeError):
    """The tree cannot be turned into a cell ledger."""


def _score_rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def cells_for_model(manifest: dict, resolved: dict, score_root: Path, model: str,
                    infra: list) -> dict:
    """One model's cells: every declared (category, entryId) pair gets exactly one state."""
    registry = manifest["c1"].get("modelRegistry", {}).get(model)
    if not registry:
        raise LedgerError(f"{model!r} has no registry directory declared")
    model_root = score_root / registry
    cells = {}
    for category in resolved["categories"]:
        name = category["category"]
        path = None
        for candidate in model_root.rglob(f"BFCL_v4_{name}_score.json"):
            path = candidate
            break
        if path is None:
            for entry in category["entryIds"]:
                cells[f"{name}::{entry}::{model}"] = {
                    "status": BLOCKED, "reason": f"no score file for {model}",
                    "tokens": 0}
            continue
        rows = _score_rows(path)
        header = rows[0] if rows else {}
        failing = {row.get("id") for row in rows[1:]}
        for entry in category["entryIds"]:
            cells[f"{name}::{entry}::{model}"] = {
                "status": TASK_FAILED if entry in failing else SCORED,
                "reason": "listed as failing in the official score file" if entry in failing
                          else "counted in the official denominator and not listed as failing",
                "tokens": None}
    for item in infra:
        if item.get("model") != model:
            continue
        key = f"{item['category']}::{item['entryId']}::{model}"
        if key in cells:
            cells[key] = {"status": INFRA_FAILED, "reason": item.get("reason", ""),
                          "tokens": int(item.get("tokens") or 0)}
    return cells


def summarise(manifest: dict, cells: dict, expected: int | None = None) -> dict:
    """`expected` is the unit being judged: the whole frame, or one model's share of it."""
    counts = {status: 0 for status in (SCORED, TASK_FAILED, INFRA_FAILED, BLOCKED)}
    for cell in cells.values():
        counts[cell["status"]] = counts.get(cell["status"], 0) + 1
    planned = int(expected if expected is not None else manifest["c1"]["plannedCells"])
    attribute = sum(counts.values())
    if attribute != planned:
        raise LedgerError(f"{attribute} classified cells against plannedCells {planned}; a cell "
                          "ledger that does not cover the frame cannot compute a share")
    infra_share = counts[INFRA_FAILED] / planned if planned else 0.0
    return {"planned": planned, "counts": counts,
            "passed": counts[SCORED],
            "scoreOverPlanned": counts[SCORED] / planned if planned else None,
            "infraShare": infra_share, "halt": infra_share > INFRA_HALT_SHARE,
            "haltRule": f"infraShare > {INFRA_HALT_SHARE}"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="BFCL per-cell outcomes and the infra share")
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--manifest", default=str(HERE / "bench.json"))
    parser.add_argument("--resolved", default=str(HERE / "resolved-ids.json"))
    parser.add_argument("--infra", default=None,
                        help="JSON file with [{category, entryId, model, reason, tokens}]")
    parser.add_argument("--setup-attempts", default=None,
                        help="JSON file with [{attempt, requests, tokens, note}] — attempts that "
                             "never reached the provider are listed, not counted as infra cells")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        resolved = json.loads(Path(args.resolved).read_text(encoding="utf-8"))
        infra = json.loads(Path(args.infra).read_text(encoding="utf-8")) if args.infra else []
        setups = (json.loads(Path(args.setup_attempts).read_text(encoding="utf-8"))
                  if args.setup_attempts else [])
        score_root = Path(args.project_root) / "score"
        cells = {}
        per_model = {}
        for model in manifest["c1"]["models"]:
            model_cells = cells_for_model(manifest, resolved, score_root, model, infra)
            cells.update(model_cells)
            per_model[model] = summarise(manifest, model_cells,
                                         expected=len(model_cells))
        overall = {"cells": cells, "perModel": per_model}
        # frame-wide share: infra cells over the whole planned frame
        infra_cells = sum(1 for cell in cells.values() if cell["status"] == INFRA_FAILED)
        planned = int(manifest["c1"]["plannedCells"])
        overall["frame"] = {
            "planned": planned, "infraCells": infra_cells,
            "infraShare": infra_cells / planned if planned else 0.0,
            "halt": (infra_cells / planned if planned else 0.0) > INFRA_HALT_SHARE,
            "counts": {status: sum(1 for cell in cells.values() if cell["status"] == status)
                       for status in (SCORED, TASK_FAILED, INFRA_FAILED, BLOCKED)},
        }
        overall["setupAttempts"] = setups
        overall["setupAttemptsNote"] = ("attempts that never reached the provider: recorded here, "
                                        "not counted as infra cells (they produced no request)")
    except (LedgerError, OSError, ValueError, KeyError) as error:
        print(f"cell-ledger: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(overall, ensure_ascii=False, indent=2))
    else:
        frame = overall["frame"]
        print(f"frame: {frame['planned']} cells -> {frame['counts']}")
        print(f"  infra share {frame['infraShare']:.1%} (halt >{INFRA_HALT_SHARE:.0%}): "
              f"{frame['halt']}")
        for model, summary in per_model.items():
            print(f"  {model}: {summary['counts']} scoreOverPlanned="
                  f"{summary['scoreOverPlanned']:.1%}")
        for attempt in setups:
            print(f"  setup attempt: {attempt.get('attempt')} requests={attempt.get('requests')} "
                  f"tokens={attempt.get('tokens')}")
    return 1 if overall["frame"]["halt"] else 0


if __name__ == "__main__":
    sys.exit(main())
