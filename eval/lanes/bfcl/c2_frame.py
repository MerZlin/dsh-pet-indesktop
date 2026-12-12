"""C2's frame, budget and dry-run — everything except the spending.

Three things this module refuses to let drift, because each of them turns a benchmark into a
number nobody can re-derive:

* **The frame.** 600 is a count, not a definition. `c2.json` states which categories make it up
  and `resolve_ids` turns that into entry ids from the pinned data: whole files where a category
  fits, otherwise the first N in the file's shipped order. There is no random draw and no
  "sample, then choose", so the same command produces the same 600 tomorrow.
* **The budget.** Requests and tokens are priced from what C1 actually measured per turn
  (DS ~19.1k in / 1.13k out, GPT ~26.4k in / 0.24k out), and stated against what is *left* of
  the DS 500M / GPT 100M caps. A ceiling is a stop, not a target.
* **The noise group.** Three runs of a fixed 20-entry subset exist to separate variance from a
  single-run number; `pass@1`, `pass^3` and the repetition rate are defined here so a report
  cannot quietly report the best of three.

Dry-run only: nothing in this module sends a request. `--verify-ids` reads the pinned data files
and needs the BFCL install; without it the command exits `2` rather than printing ids it invented.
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

MANIFEST = HERE / "c2.json"

#: The two hard caps the user set. C2 states its ceilings against what is left of these.
HARD_CAPS = {"ds": 500_000_000, "gpt-sol": 100_000_000}

#: Fraction of a frame's planned cells that may be infrastructure failures before it stops.
INFRA_HALT_SHARE = 0.10


class FrameError(RuntimeError):
    """The manifest cannot be used as written. Never a verdict about a model."""


def load(path: Path = MANIFEST) -> dict:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    for required in ("frames", "budget", "measuredRates", "noiseGroup", "dataPins"):
        if required not in document:
            raise FrameError(f"{path.name} has no {required!r} block")
    return document


def frame(manifest: dict, name: str) -> dict:
    """One frame with its arithmetic checked against its own composition."""
    if name not in manifest["frames"]:
        raise FrameError(f"unknown frame {name!r}; have {sorted(manifest['frames'])}")
    declared = dict(manifest["frames"][name])
    composition = declared["composition"]
    entries = sum(composition.values())
    if entries != declared["scoredEntriesPerModel"]:
        raise FrameError(f"{name}: composition sums to {entries}, declared "
                         f"{declared['scoredEntriesPerModel']}")
    for category, wanted in composition.items():
        pinned = manifest["dataPins"].get(category)
        if pinned is None:
            raise FrameError(f"{name} names {category!r}, which has no data pin")
        if wanted > pinned["entries"]:
            raise FrameError(f"{name}: {category} wants {wanted} entries, the pinned file has "
                             f"{pinned['entries']}")
    return {"name": name, "composition": composition, "entries": entries,
            "assistantTurns": declared["assistantTurnsPerModel"],
            "what": declared["what"], "note": declared.get("note")}


def resolve_ids(manifest: dict, name: str) -> dict:
    """`{category: [entryId, ...]}` from the pinned data, in the file's shipped order.

    Needs the BFCL install because the ids live in its data files, and the pin is checked
    against the bytes on disk — a frame whose data moved is a different frame.
    """
    try:
        from bfcl_eval.utils import load_dataset_entry
    except Exception as error:  # noqa: BLE001 - no package means the ids cannot be derived
        raise FrameError(
            "the official bfcl package is not importable here "
            f"({type(error).__name__}); the entry ids live in its pinned data and inventing "
            "them would be the one thing this module must not do") from None
    resolved = {}
    for category, wanted in frame(manifest, name)["composition"].items():
        entries = load_dataset_entry(category)
        ids = [entry["id"] for entry in entries][:wanted]
        if len(ids) != wanted:
            raise FrameError(f"{category}: wanted {wanted} ids, the data has "
                             f"{len(entries)}")
        resolved[category] = ids
    return resolved


def data_pin_check(manifest: dict) -> list:
    """Problems with the pins: a digest that moved means the frame names data that is gone."""
    problems = []
    try:
        import bfcl_eval  # the package root holds `data/`; eval_config sits one level deeper
    except Exception:  # noqa: BLE001
        return ["the official bfcl package is not importable, so the pins cannot be checked"]
    data_root = Path(bfcl_eval.__file__).resolve().parent / "data"
    for category, pinned in manifest["dataPins"].items():
        path = data_root / pinned["file"]
        if not path.is_file():
            problems.append(f"{category}: {pinned['file']} is not on disk")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != pinned["sha256"]:
            problems.append(f"{category}: {pinned['file']} is {actual[:12]}…, pinned "
                            f"{pinned['sha256'][:12]}… — the frame names data that moved")
    return problems


def budget(manifest: dict, name: str) -> dict:
    """Requests and tokens for one frame, per model, against what is left of the hard caps.

    Requests come from `c2.requestModel`: single-turn categories cost one query per entry,
    multi-turn categories cost `queriesPerTurn` (measured on C1's real result files) per turn,
    with a stated headroom. Pricing turns 1:1 — the old error — understates a multi-turn frame
    by a factor of two to six.
    """
    declared = manifest["budget"]["perFrame"][name]
    priced = declared.get("priced")
    if not priced:
        raise FrameError(f"{name}: no priced block; requests cannot be claimed without the "
                         "measured request model")
    plan = {}
    for model, cap_key, ceiling_key, key in (
            ("ds/deepseek-flash", "ds", "dsTokensCeiling", "ds"),
            ("gpt-6.2-sol", "gpt-sol", "gptTokensCeiling", "gpt")):
        spent = int(manifest["budget"]["alreadySpent"][cap_key])
        left = HARD_CAPS[cap_key] - spent
        ceiling = int(declared[ceiling_key])
        wanted = int(priced[key]["tokensPriced"])
        worst = int(priced[key]["tokensWorstObserved"])
        if ceiling > left:
            raise FrameError(f"{name}/{model}: ceiling {ceiling:,} exceeds the {left:,} left under "
                             f"the cap ({spent:,} already spent)")
        if wanted > ceiling and not declared.get("affordabilityWarning"):
            raise FrameError(f"{name}/{model}: priced use {wanted:,} exceeds its own stop line "
                             f"{ceiling:,} and the frame does not say so; an unaffordable frame "
                             "must be declared, not discovered mid-run")
        plan[model] = {"requests": int(priced[key]["requestsPriced"]),
                       "requestsWorstObserved": int(priced[key]["requestsWorstObserved"]),
                       "tokensPriced": wanted, "ceiling": ceiling,
                       "declaredUnaffordable": bool(declared.get("affordabilityWarning")),
                       "cap": HARD_CAPS[cap_key], "alreadySpent": spent, "leftUnderCap": left,
                       "affordableAtMean": wanted <= left,
                       "affordableAtWorst": worst <= left,
                       "headroomFraction": round(ceiling / left, 4)}
    return plan


def infra_halt(cells_by_model: dict, planned_per_model: int) -> dict:
    """Per-model infra halt. One model's infrastructure cannot be diluted by the other's health.

    `cells_by_model` is `{model: {"infraFailed": n}}`; the denominator is that model's own
    planned cell count (600 for this lane), never the two models' sum. A frame-wide figure is
    reported beside it for reading only — it never decides.
    """
    decisions, halting = {}, []
    for model, facts in cells_by_model.items():
        failed = int(facts.get("infraFailed", 0))
        share = failed / planned_per_model if planned_per_model else 0.0
        halt = share > INFRA_HALT_SHARE
        decisions[model] = {"infraFailed": failed, "planned": planned_per_model,
                            "share": round(share, 6), "halt": halt}
        if halt:
            halting.append(model)
    combined_failed = sum(int(facts.get("infraFailed", 0)) for facts in cells_by_model.values())
    combined_planned = planned_per_model * len(cells_by_model)
    return {"perModel": decisions, "haltingModels": halting,
            "stop": bool(halting),
            "frameWide": {"infraFailed": combined_failed, "planned": combined_planned,
                          "share": round(combined_failed / combined_planned, 6)
                          if combined_planned else 0.0,
                          "note": "reported for reading only; it never decides a stop"}}


def repetition_rate(verdicts: dict) -> dict:
    """Repetition over the *official per-entry verdict sequence*, not over text or tokens.

    `verdicts` is `{entryId: [verdict_run1, verdict_run2, verdict_run3]}` where a verdict is what
    the official checker said ("pass"/"fail"). Counting identical text would measure sampling
    temperature; counting identical tokens would measure nothing about correctness.
    """
    if not verdicts:
        return {"entries": 0, "identicalAcrossRuns": 0, "repetitionRate": None,
                "basedOn": "official per-entry verdicts"}
    identical = sum(1 for runs in verdicts.values()
                    if len(runs) == 3 and len(set(runs)) == 1)
    return {"entries": len(verdicts), "identicalAcrossRuns": identical,
            "repetitionRate": round(identical / len(verdicts), 6),
            "basedOn": "official per-entry verdicts"}


def noise_plan(manifest: dict) -> dict:
    """The three-run subset, with the three metrics defined apart from each other."""
    group = manifest["noiseGroup"]
    composition = {key: value for key, value in group["composition"].items()
                   if isinstance(value, int)}
    entries = sum(composition.values())
    return {"composition": composition, "entries": entries, "runs": int(group["runs"]),
            "requestsPerModel": entries * int(group["runs"]),
            "metrics": dict(group["metrics"]),
            "reporting": group["reporting"],
            "denominator": {"perModel": entries, "runs": int(group["runs"]),
                            "scoredCellsPerModel": entries * int(group["runs"]),
                            "note": "the noise group has its own denominator; it never enters "
                                    "the 600-entry frame's denominator or vice versa"},
            "verdictIdentity": "official per-entry verdict (pass/fail) from each run's score file"}


def stop_rules(manifest: dict) -> dict:
    rules = dict(manifest["budget"]["stopRules"])
    rules["infraHaltShare"] = INFRA_HALT_SHARE
    return rules


def plan(manifest: dict) -> dict:
    """Everything a reader needs before authorising a frame, as one document."""
    return {
        "laneId": manifest["laneId"],
        "status": manifest["status"],
        "scoreKind": manifest["scoreKind"],
        "selectionRule": manifest["selectionRule"],
        "frames": {name: frame(manifest, name) for name in manifest["frames"]},
        "budget": {name: budget(manifest, name) for name in manifest["frames"]},
        "noise": noise_plan(manifest),
        "infraHaltRule": {"scope": "per model", "denominator": "that model's planned cells",
                          "threshold": INFRA_HALT_SHARE,
                          "notAveraged": "a clean model never offsets a failing one"},
        "stopRules": stop_rules(manifest),
        "checkpoint": manifest["checkpoint"],
        "routePolicy": manifest["routePolicy"],
        "decisionOptions": manifest["decisionOptions"],
        "notAuthorized": manifest["notAuthorized"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="C2 frame, budget and dry-run")
    parser.add_argument("--plan", action="store_true", help="print the plan; sends nothing")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verify-ids", action="store_true",
                        help="derive the entry ids from the pinned data and check the pins")
    parser.add_argument("--frame", default=None, help="restrict --verify-ids to one frame")
    args = parser.parse_args(argv)
    try:
        manifest = load()
        payload = plan(manifest)
        if args.verify_ids:
            names = [args.frame] if args.frame else list(manifest["frames"])
            ids = {name: resolve_ids(manifest, name) for name in names}
            payload["ids"] = {name: {category: {"count": len(entries),
                                               "first": entries[:3], "last": entries[-1:]}
                                     for category, entries in resolved.items()}
                              for name, resolved in ids.items()}
            payload["pinProblems"] = data_pin_check(manifest)
            if payload["pinProblems"]:
                print(json.dumps(payload["pinProblems"], ensure_ascii=False, indent=2))
                return 1
    except FrameError as error:
        print(f"c2-frame: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    for name, spec in payload["frames"].items():
        costs = payload["budget"][name]
        print(f"{name}: {spec['entries']} entries / {spec['assistantTurns']} turns per model")
        for model, cost in costs.items():
            print(f"  {model}: {cost['requests']} requests (worst observed "
                  f"{cost['requestsWorstObserved']}), {cost['tokensPriced']:,} tokens priced, "
                  f"ceiling {cost['ceiling']:,} (left under cap {cost['leftUnderCap']:,}); "
                  f"affordable at mean={cost['affordableAtMean']} "
                  f"at worst={cost['affordableAtWorst']}")
    noise = payload["noise"]
    print(f"noise: {noise['entries']} entries x {noise['runs']} runs = "
          f"{noise['requestsPerModel']} requests per model")
    print("  metrics:", ", ".join(f"{key}={value}" for key, value in noise["metrics"].items()))
    print("stop rules:", json.dumps(payload["stopRules"], ensure_ascii=False))
    print("not authorized:", "; ".join(payload["notAuthorized"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
