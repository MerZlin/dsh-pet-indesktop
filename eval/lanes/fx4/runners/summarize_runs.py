"""Read the run bundles of a label and print one table of measured facts.

Why a tool instead of hand-copied numbers: every figure in the H0-D report has to come
from the bundle the run wrote (exit codes, request counts, tokens, durations, verdicts),
and re-typing them is how a report ends up describing a different run than the disk.

    python summarize_runs.py --label h0d                 # fx4/runs/<label>/*
    python summarize_runs.py --root ../../fx1/runs/scenario --label h0d

Writes `<root>/<label>/matrix.json` next to the cells, prints a short table.
Exit code 0 when every bundle is complete (its required parts are present).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "bundle45.py").is_file()), None)
sys.path.insert(0, str(_H0C / "common"))

import bundle45 as B  # noqa: E402


def usage_of(cell_root: Path) -> dict:
    """Tokens and cache as the run recorded them -- never as an estimate of money."""
    summary_path = cell_root / "run" / "summary.json"
    if not summary_path.is_file():
        return {"tokensMeasured": None, "tokensEstimated": None,
                "usageComplete": None, "cacheRows": 0, "cachedInputTokens": None}
    summary = B.read_json(summary_path)
    requests = summary.get("requestUsage") or []
    cache_rows = [row for row in requests if isinstance(row, dict) and row.get("cache")]
    cached = [row.get("cache") or {} for row in cache_rows]
    return {"tokensMeasured": summary.get("tokensMeasured"),
            "tokensEstimated": summary.get("tokensEstimated"),
            "usageComplete": summary.get("usageComplete"),
            "usageMissingRequests": summary.get("usageMissingRequests"),
            "modelCalls": summary.get("modelCalls"),
            "cacheRows": len(cache_rows),
            "cachedInputTokens": [row.get("cachedDelta") for row in cached]}


def row_for(cell_root: Path) -> dict:
    manifest = B.read_json(cell_root / "bundle.json")
    verifier = manifest.get("verifier") or {}
    return {
        "scenario": manifest.get("scenario"),
        "sample": manifest.get("sample"),
        "runRoot": str(cell_root),
        "judgedExitCode": (manifest.get("judged") or {}).get("exitCode"),
        "judgedDurationMs": (manifest.get("judged") or {}).get("durationMs"),
        "tapRequests": (manifest.get("tap") or {}).get("requests"),
        "modelsRequests": (manifest.get("tap") or {}).get("modelsRequests"),
        "verifierExitCode": verifier.get("exitCode"),
        "verifierVerdict": verifier.get("verdict"),
        "verifierChecks": verifier.get("checks"),
        "verifierFailed": verifier.get("failed"),
        "leftoverProcesses": len(manifest.get("leftoverProcesses") or []),
        "secretsLeaked": manifest.get("secretsLeaked"),
        "missingParts": manifest.get("missingParts"),
        "provider": manifest.get("provider"),
        "usage": usage_of(cell_root),
        "deviations": manifest.get("deviations"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="one table of measured run facts")
    parser.add_argument("--root", default=str(HERE.parent / "runs"))
    parser.add_argument("--label", default="h0d")
    arguments = parser.parse_args()
    base = Path(arguments.root) / arguments.label
    cells = sorted(path.parent for path in base.glob("*/bundle.json"))
    rows = [row_for(cell) for cell in cells]
    problems = [row for row in rows if row["missingParts"]]
    payload = {"label": arguments.label, "root": str(base), "cells": len(rows),
               "tapRequests": sum(int(row["tapRequests"] or 0) for row in rows),
               "realProviderCalls": sum(int((row["provider"] or {}).get(
                   "realProviderCalls") or 0) for row in rows),
               "rows": rows}
    B.write_json(base / "matrix.json", payload)
    print(f"{'sample':38} {'exit':>4} {'req':>4} {'dur':>7} {'verifier':>8} "
          f"{'failed':>6} {'left':>4}")
    for row in rows:
        print(f"{row['sample']:38} {str(row['judgedExitCode']):>4} "
              f"{str(row['tapRequests']):>4} {str(row['judgedDurationMs']):>7} "
              f"{str(row['verifierExitCode']):>8} "
              f"{len(row['verifierFailed'] or []):>6} {row['leftoverProcesses']:>4}")
    print(f"cells={len(rows)} requests={payload['tapRequests']} "
          f"realProviderCalls={payload['realProviderCalls']} "
          f"problems={len(problems)} matrix={base / 'matrix.json'}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
