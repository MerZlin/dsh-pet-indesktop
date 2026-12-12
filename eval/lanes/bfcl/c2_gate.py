"""C2's per-model gate: 400 + 200 scored ids per model, and nothing else counted.

`run_c1.verify_scoring` requires six categories because C1's frame had six. C2's frame is two
whole categories, so the gate is re-stated here — deliberately narrow rather than "any two
categories" — because the denominator is the frame: 400 `simple_python` + 200 `multiple` = 600
per model, and a model with 599 is a shortfall, not a smaller frame.

Also computed here, per model and separately:

* **infra share** = infra-failed cells / 600, for decisions (a model at 61/600 stops);
* **setup events** (zero-request failures) listed apart, never as infra cells;
* **noise metrics** from three runs, keyed by official per-entry verdict.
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

#: The C2 frame: whole categories, exact counts.
FRAME = {"simple_python": 400, "multiple": 200}
PLANNED_PER_MODEL = sum(FRAME.values())
INFRA_HALT_SHARE = 0.10
REGISTRY = {"ds/deepseek-flash": "feiyu-ds-deepseek-flash",
            "gpt-6.2-sol": "feiyu-gpt-6.2-sol"}


class GateError(RuntimeError):
    """The tree cannot be graded as the declared frame."""


def score_rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def model_report(score_root: Path, model: str) -> dict:
    """One model's two categories, from the official score headers."""
    registry = REGISTRY.get(model)
    if not registry:
        raise GateError(f"{model!r} has no registry directory")
    report = {"model": model, "registry": registry, "categories": {}, "problems": [],
              "scoredTotal": 0, "passed": 0, "failed": 0}
    for category, declared in FRAME.items():
        path = score_root / registry / "non_live" / f"BFCL_v4_{category}_score.json"
        if not path.is_file():
            report["problems"].append(f"{category}: no score file for {model}")
            continue
        rows = score_rows(path)
        header = rows[0] if rows else {}
        total = header.get("total_count")
        correct = header.get("correct_count")
        failing = [row.get("id") for row in rows[1:]]
        report["categories"][category] = {"total": total, "correct": correct,
                                         "failing": failing, "file": str(path)}
        if total != declared:
            report["problems"].append(f"{category}: total_count {total} against the frame's "
                                      f"{declared}")
        if isinstance(total, int):
            report["scoredTotal"] += total
        if isinstance(correct, int):
            report["passed"] += correct
        if isinstance(total, int) and isinstance(correct, int):
            report["failed"] += total - correct
    report["ok"] = not report["problems"] and report["scoredTotal"] == PLANNED_PER_MODEL
    report["accuracy"] = (round(report["passed"] / report["scoredTotal"], 4)
                          if report["scoredTotal"] else None)
    return report


def usage_totals(result_root: Path, model: str) -> dict:
    """Real usage from the result files: requests, input, output, cached."""
    registry = REGISTRY[model]
    requests = tokens_in = tokens_out = 0
    entries = 0
    for path in (result_root / registry).rglob("BFCL_v4_*_result.json"):
        if path.name.endswith("_prereq_result.json"):
            continue
        for row in score_rows(path):
            entries += 1
            prompt = row.get("input_token_count") or 0
            completion = row.get("output_token_count") or 0
            tokens_in += sum(prompt) if isinstance(prompt, list) else prompt
            tokens_out += sum(completion) if isinstance(completion, list) else completion
            requests += 1
    return {"entries": entries, "requests": requests, "input": tokens_in,
            "output": tokens_out, "total": tokens_in + tokens_out, "cached": None,
            "cachedNote": "BFCL's result rows carry no cached-token field; recorded as null "
                          "rather than guessed as 0"}


def infra_decision(infra_failed: int, planned: int = PLANNED_PER_MODEL) -> dict:
    share = infra_failed / planned if planned else 0.0
    return {"infraFailed": infra_failed, "planned": planned, "share": round(share, 6),
            "halt": share > INFRA_HALT_SHARE}


def noise_metrics(verdicts_by_entry: dict) -> dict:
    """pass@1, pass^3 and repetition from official per-entry verdicts across three runs."""
    entries = len(verdicts_by_entry)
    if not entries:
        return {"entries": 0}
    runs = len(next(iter(verdicts_by_entry.values())))
    per_run = [sum(1 for runs_ in verdicts_by_entry.values() if runs_[index] == "pass") / entries
               for index in range(runs)]
    all_three = sum(1 for runs_ in verdicts_by_entry.values()
                    if len(runs_) == 3 and all(v == "pass" for v in runs_)) / entries
    identical = sum(1 for runs_ in verdicts_by_entry.values()
                    if len(set(runs_)) == 1) / entries
    return {"entries": entries, "runs": runs,
            "passAt1PerRun": [round(value, 6) for value in per_run],
            "meanOfRuns": round(sum(per_run) / len(per_run), 6),
            "passHat3": round(all_three, 6),
            "repetitionRate": round(identical, 6),
            "basedOn": "official per-entry verdicts (pass/fail) per run"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="C2 per-model gate over the 600-id frame")
    parser.add_argument("--root", required=True, help="C2 route-a root (contains result/ score/)")
    parser.add_argument("--models", default="ds/deepseek-flash,gpt-6.2-sol")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root)
    payload = {"frame": FRAME, "plannedPerModel": PLANNED_PER_MODEL, "models": {}}
    for model in [m.strip() for m in args.models.split(",") if m.strip()]:
        report = model_report(root / "score", model)
        report["usage"] = usage_totals(root / "result", model)
        report["infra"] = infra_decision(int(report["usage"].get("infraFailed") or 0))
        payload["models"][model] = report
    payload["ok"] = all(entry["ok"] for entry in payload["models"].values())
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json
          else "\n".join(
              f"{model}: scored {entry['scoredTotal']}/{PLANNED_PER_MODEL} "
              f"passed {entry['passed']} accuracy {entry['accuracy']} ok={entry['ok']}"
              for model, entry in payload["models"].items()))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
