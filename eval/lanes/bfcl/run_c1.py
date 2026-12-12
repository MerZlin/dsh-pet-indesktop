"""The BFCL C1 matrix: 6 categories x 3 frozen entries x 2 models, as commands that run.

Why this file exists
--------------------
C0 shipped a manifest promising 36 cells and a command line that named one category. Between
those two lies everything that can go wrong quietly: a category that never runs, an entry id
that the loader silently drops, a model that appears in the frame and never in a command. The
matrix is therefore computed here, printed here, and asserted by tests — a promise that is not
a list of cells is a sentence.

The one mechanism that actually binds the frozen entries
-------------------------------------------------------
`bfcl generate --test-category C` runs a whole category. The official way to run *named*
entries is `--run-ids`, which ignores `--test-category` and takes both the categories and the
ids from `test_case_ids_to_generate.json` under `BFCL_PROJECT_ROOT`
(`bfcl_eval/_llm_response_generation.py::get_involved_test_entries`). Two consequences this
module encodes rather than remembers:

* the id file is the binding, so C1 writes it before any request and never re-derives it;
* BFCL's project root is an environment variable, so the id file, the results and the scores
  all live under the run directory instead of inside site-packages (`BFCL_PROJECT_ROOT`,
  `bfcl_eval/constants/eval_config.py`).

Route (a) measures a model, route (b) would measure this harness
---------------------------------------------------------------
`bfcl generate` does the inference and `bfcl evaluate` does the judging, so a score produced
this way is *a model profile under BFCL's harness*. It is not a score of `pet-harness`, and
the plan says so in a machine-readable field (`claim`) rather than in a footnote. Route (b) —
our harness emitting BFCL's result JSON so the official checkers grade ours — needs an adapter
that does not exist; `route_b_status()` returns it as blocked with the gate it must pass.

Exit codes: `0` planned, `1` the plan contradicts the manifest or a route is blocked,
`2` could not run as asked (missing files, missing official package).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANE = HERE
EVAL_ROOT = HERE.parents[1]
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: The only routes a cell may take. `a` is model inference under BFCL's own harness;
#: `b` is our harness graded by BFCL's checkers, which needs an adapter.
ROUTES = ("a-official-generate", "b-harness-adapter")

#: What a route (a) score is allowed to be called.
ROUTE_A_CLAIM = "model-profile-under-official-bfcl-harness"

#: The file name BFCL reads its id selection from, under `BFCL_PROJECT_ROOT`.
ID_FILE_NAME = "test_case_ids_to_generate.json"


class LaneError(RuntimeError):
    """The lane's own files cannot be used as written. Never a verdict about a model."""


def load(lane_dir: Path = LANE) -> tuple:
    """`(manifest, resolved)` for this lane, from the files beside this script."""
    manifest = json.loads((lane_dir / "bench.json").read_text(encoding="utf-8"))
    resolved = json.loads((lane_dir / "resolved-ids.json").read_text(encoding="utf-8"))
    return manifest, resolved


def _by_category(resolved: dict) -> dict:
    return {category["category"]: category for category in resolved["categories"]}


def matrix(manifest: dict, resolved: dict) -> list:
    """The declared frame as 36 cells: one per (category, frozen entry, model).

    A *cell* here is the scored unit the ledger divides by, so it is one entry under one
    model — not one `bfcl generate` invocation. Twelve invocations (6 categories × 2 models)
    produce the 36 cells, because one invocation covers three frozen entries; `commands()`
    is that mapping and the two counts are asserted separately rather than conflated.
    """
    c1 = manifest["c1"]
    categories = _by_category(resolved)
    cells = []
    for category in c1["categories"]:
        declared = categories.get(category)
        if declared is None:
            raise LaneError(f"c1.categories names {category!r}, which resolved-ids.json "
                            "does not describe")
        if len(declared["entryIds"]) != c1["entriesPerCategory"]:
            raise LaneError(
                f"{category}: {len(declared['entryIds'])} frozen ids against "
                f"entriesPerCategory={c1['entriesPerCategory']}")
        for model in c1["models"]:
            for entry in declared["entryIds"]:
                cells.append({
                    "cellId": f"{category}::{entry}::{model}",
                    "category": category,
                    "generalCategory": declared["generalCategory"],
                    "entryId": entry,
                    "entryIds": list(declared["entryIds"]),
                    "prerequisiteIds": list(declared.get("prerequisiteIds") or []),
                    "model": model,
                    "pool": _pool_of(manifest, model),
                    "route": c1["route"],
                })
    planned = len(c1["categories"]) * c1["entriesPerCategory"] * len(c1["models"])
    if len(cells) != planned:
        raise LaneError(f"the matrix holds {len(cells)} cells but the arithmetic promises "
                        f"{planned}")
    if len(cells) != c1["plannedCells"]:
        raise LaneError(
            f"the matrix holds {len(cells)} cells while c1.plannedCells says "
            f"{c1['plannedCells']}; the denominator and the runner must be the same promise")
    return cells


def _pool_of(manifest: dict, model: str) -> str:
    pools = manifest["c1"]["modelPools"]
    if model not in pools:
        raise LaneError(f"model {model!r} has no declared pool in c1.modelPools; a call with "
                        "no pool is spend no ceiling covers")
    return pools[model]


def id_file_payload(resolved: dict) -> dict:
    """The `test_case_ids_to_generate.json` body: scored ids per category, plus prerequisites.

    Prerequisites travel under the same category key because that is the key the loader
    expands; listing them nowhere would leave `depends_on` pointing at entries that are never
    generated, and the memory cells would fail for a reason that has nothing to do with the
    model.
    """
    payload = {}
    for category in resolved["categories"]:
        ids = list(category["entryIds"]) + list(category.get("prerequisiteIds") or [])
        payload[category["category"]] = ids
    return payload


def selections(resolved: dict) -> dict:
    """`{"scored": [...], "prerequisites": [...]}` — the two halves the id file mixes.

    The file has to mix them (one key per category); a reader must not, because only the
    scored half may enter a denominator.
    """
    scored = [entry for category in resolved["categories"] for entry in category["entryIds"]]
    prerequisites = [entry for category in resolved["categories"]
                     for entry in (category.get("prerequisiteIds") or [])]
    return {"scored": scored, "prerequisites": prerequisites}


def write_id_file(directory, resolved: dict) -> Path:
    """Write the binding file where BFCL looks for it; returns the path written."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ID_FILE_NAME
    path.write_text(json.dumps(id_file_payload(resolved), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def commands(manifest: dict, resolved: dict, result_dir: str = "result") -> list:
    """The official commands, one per (model, category), each pinned to the frozen ids.

    `--run-ids` makes the id file authoritative, so the category argument is retained only as
    documentation of intent. `--partial-eval` is used at scoring time because the frame is
    deliberately partial; the ledger's denominator stays 36 regardless.
    """
    c1 = manifest["c1"]
    categories = _by_category(resolved)
    out = []
    for model in c1["models"]:
        for category in c1["categories"]:
            declared = categories[category]
            out.append({
                "modelId": model,
                "pool": _pool_of(manifest, model),
                "categories": [category],
                "entryIds": list(declared["entryIds"]),
                "prerequisiteIds": list(declared.get("prerequisiteIds") or []),
                "cells": len(declared["entryIds"]),
                "generate": [
                    "bfcl", "generate",
                    "--model", model,
                    "--test-category", category,
                    "--run-ids",
                    "--result-dir", result_dir,
                ],
                "evaluate": [
                    "bfcl", "evaluate",
                    "--model", model,
                    "--test-category", category,
                    "--result-dir", result_dir,
                    "--score-dir", "score",
                    "--partial-eval",
                ],
                "env": {"BFCL_PROJECT_ROOT": "<run>", ID_FILE_NAME: ID_FILE_NAME},
            })
    return out


def route_b_status(manifest: dict) -> dict:
    """Why our harness cannot yet be graded by BFCL, and what would have to be true."""
    declared = manifest["c1"].get("routeB") or {}
    if not declared:
        raise LaneError("c1.routeB is missing: route (b) has no gate, so nothing blocks it")
    return {"status": declared["status"], "what": declared["what"], "why": declared["why"],
            "requires": list(declared.get("requires") or []),
            "gate": declared.get("gate"),
            # an implemented route carries its mode and its remaining gaps; a blocked one does not
            "implemented": declared.get("implemented"),
            "remaining": list(declared.get("remaining") or [])}


def plan(manifest: dict, resolved: dict) -> dict:
    """Everything a reader needs before C1 spends anything, as one document."""
    cells = matrix(manifest, resolved)
    routes = sorted({cell["route"] for cell in cells})
    categories = _by_category(resolved)
    c1 = manifest["c1"]
    per_model_requests = sum(len(categories[name]["entryIds"])
                             + len(categories[name].get("prerequisiteIds") or [])
                             for name in c1["categories"])
    by_model = {}
    for model in c1["models"]:
        by_model[model] = {
            "pool": _pool_of(manifest, model),
            "cells": len(c1["categories"]) * c1["entriesPerCategory"],
            "requests": per_model_requests,
            "invocations": len(c1["categories"]),
        }
    counts = {}
    for cell in cells:
        counts[cell["category"]] = counts.get(cell["category"], 0) + 1
    return {
        "laneId": manifest["laneId"],
        "route": c1["route"],
        "routes": routes,
        "claim": c1["claim"],
        "cells": len(cells),
        "plannedCells": c1["plannedCells"],
        "scoreKind": manifest["scoreKind"],
        "categories": counts,
        "byModel": by_model,
        "invocations": len(commands(manifest, resolved)),
        "prerequisiteCallsPerModel": sum(len(categories[name].get("prerequisiteIds") or [])
                                         for name in c1["categories"]),
        "routeB": route_b_status(manifest),
        "cellList": cells,
        "commands": commands(manifest, resolved),
    }


#: How the pinned evaluator decides which rows it scores: read from the package's own source,
#: then proven by running it over a fixture (`verify_scoring`, and the C0 report). Every line
#: names a code location, not an inference from the spelling of an id.
SCORING_MECHANISM = {
    "promptLoader": "eval_runner.evaluate_task loads prompts with include_prereq=False, so a "
                    "prerequisite can never be inside the scored prompt list",
    "prereqSkip": "eval_runner.runner derives the category from the *result file* and skips it "
                  "when is_memory_prereq(category); prerequisites have their own file",
    "writeGrouping": "BaseHandler.write groups rows by extract_test_category_from_id(id), so a "
                     "prerequisite id lands in BFCL_v4_<cat>_prereq_result.json, never in the "
                     "scored BFCL_v4_<cat>_result.json",
    "denominator": "eval_runner_helper.save_eval_results sets total_count = len(model_result) "
                   "of the scored file and writes it into the score header",
    "consequence": "prerequisite rows are billed and never counted; placing them in the scored "
                   "file makes the evaluator abort (AssertionError: 13 != 3) instead of "
                   "quietly scoring 28",
    "provenBy": "official eval_runner.main() over a 3-scored + 10-prerequisite fixture, "
                "2026-11-23, 0 model requests",
}


def scoring_contract(resolved: dict) -> dict:
    """What the official score files must say if the frame was scored as declared.

    This is the *pre-run* statement: one scored file per category holding exactly the frozen
    ids, and no `_prereq` score file. After a run it is compared with what the official
    evaluator wrote — never used to rewrite the score.
    """
    per_category = {category["category"]: list(category["entryIds"])
                    for category in resolved["categories"]}
    prerequisites = [entry for category in resolved["categories"]
                     for entry in (category.get("prerequisiteIds") or [])]
    return {
        "scoredIdsPerCategory": per_category,
        "scoredTotal": sum(len(ids) for ids in per_category.values()),
        "prerequisiteIds": prerequisites,
        "prerequisiteTotal": len(prerequisites),
        "forbiddenScoreFiles": [f"BFCL_v4_{category['category']}_prereq_score.json"
                                for category in resolved["categories"]
                                if category.get("prerequisiteIds")],
        "expectedScoreHeader": "BFCL_v4_<category>_score.json row 0 carries total_count",
        "mechanism": SCORING_MECHANISM,
    }


def result_file_layout(resolved: dict) -> dict:
    """`{resultFileName: [entryId, ...]}` from the package's own grouping function.

    Derived, not assumed: `extract_test_category_from_id` is the function `BaseHandler.write`
    uses to choose a result file, so this is what the generator will write. Without the
    official package it raises — a grouping invented here proves nothing about BFCL.
    """
    try:
        from bfcl_eval.utils import extract_test_category_from_id
    except Exception as error:  # noqa: BLE001 - any import failure means "cannot derive"
        raise LaneError(
            "the official bfcl package is not importable here "
            f"({type(error).__name__}: {error}); grouping result files without it would be "
            "this lane's guess rather than BFCL's rule") from None
    layout: dict = {}
    for category in resolved["categories"]:
        for entry in list(category["entryIds"]) + list(category.get("prerequisiteIds") or []):
            name = f"BFCL_v4_{extract_test_category_from_id(entry)}_result.json"
            layout.setdefault(name, []).append(entry)
    return layout


def _score_rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _check_one_category(path: Path, category: str, declared: list) -> tuple:
    """`(found, problems)` for one category's score file, in BFCL's own format.

    BFCL writes a row only for an entry that did **not** pass (`correct_count` counts the
    rest), so the row ids are the failures, not the scored set. The contract is therefore:
    the denominator equals the declared count, every listed failure is a declared id, and the
    arithmetic (rows == total_count - correct_count) holds.
    """
    rows, problems = _score_rows(path), []
    header = rows[0] if rows else {}
    found = {"totalCount": header.get("total_count"),
             "ids": [row.get("id") for row in rows[1:]],
             "file": str(path), "correctCount": header.get("correct_count")}
    if header.get("total_count") != len(declared):
        problems.append(f"{category}: official total_count {header.get('total_count')} against "
                        f"{len(declared)} declared scored ids")
    failing = {row.get("id") for row in rows[1:]}
    if not failing <= set(declared):
        problems.append(f"{category}: score rows name ids outside the frozen list: "
                        f"{sorted(failing - set(declared))}")
    correct = header.get("correct_count")
    if isinstance(correct, int) and isinstance(header.get("total_count"), int) \
            and len(rows) - 1 != header["total_count"] - correct:
        problems.append(f"{category}: {len(rows) - 1} failing row(s) disagree with "
                        f"total_count {header['total_count']} - correct_count {correct}")
    return found, problems


def verify_scoring(project_root, lane_dir: Path = LANE, models=None,
                   partial_model: str | None = None) -> tuple:
    """Per-model check of the official score tree. Reads files only.

    Each declared model has its own directory under `score/`. A model passes only when all six
    declared categories are there, each with the declared denominator, no prerequisite score
    file, and 18 scored ids in total. Two partial models can never add up to one complete one:
    the union is not the unit of judgement, the model is.

    `partial_model` is a deliberately narrower, explicitly named mode (one model only). It says
    so in its payload (`gateKind`) so it cannot be quoted as the two-model gate.
    """
    manifest, resolved = load(lane_dir)
    contract = scoring_contract(resolved)
    registry = manifest["c1"].get("modelRegistry") or {}
    declared_models = list(manifest["c1"]["models"])
    chosen = [partial_model] if partial_model else (list(models) if models else declared_models)
    unknown = [model for model in chosen if model not in declared_models]
    if unknown:
        raise LaneError(f"{unknown} are not models this lane declares ({declared_models})")

    score_root = Path(project_root) / "score"
    problems: list = []
    per_model: dict = {}
    prereq_files: list = []
    seen_dirs: set = set()

    for model in chosen:
        registry_name = registry.get(model)
        if not registry_name:
            raise LaneError(f"model {model!r} has no declared registry name in "
                            "c1.modelRegistry; the score directory cannot be located")
        model_root = score_root / registry_name
        seen_dirs.add(registry_name)
        entry = {"registryName": registry_name, "categories": {}, "missing": [],
                 "scoredTotal": 0, "problems": []}
        if not model_root.is_dir():
            entry["missing"] = list(contract["scoredIdsPerCategory"])
            entry["problems"].append(f"no score directory for {model} ({model_root})")
        else:
            files = sorted(model_root.rglob("BFCL_v4_*_score.json"))
            for path in files:
                if path.name.endswith("_prereq_score.json"):
                    prereq_files.append(str(path))
                    entry["problems"].append(f"{path.name} exists under {model}: the evaluator "
                                             "scored prerequisite rows")
                    continue
                category = path.name[len("BFCL_v4_"):-len("_score.json")]
                declared = contract["scoredIdsPerCategory"].get(category)
                if declared is None:
                    entry["problems"].append(f"{category}: a score file for a category this "
                                             "lane does not declare")
                    continue
                found, problems_here = _check_one_category(path, category, declared)
                entry["categories"][category] = found
                entry["problems"].extend(problems_here)
            for category in contract["scoredIdsPerCategory"]:
                if category not in entry["categories"]:
                    entry["missing"].append(category)
                    entry["problems"].append(f"{category}: declared but no score file for {model}")
            entry["scoredTotal"] = sum(int(found["totalCount"]) for found in
                                       entry["categories"].values()
                                       if isinstance(found["totalCount"], int))
            if not entry["missing"] and entry["scoredTotal"] != contract["scoredTotal"]:
                entry["problems"].append(f"{model}: {entry['scoredTotal']} scored ids against the "
                                         f"declared {contract['scoredTotal']}")
        entry["ok"] = not entry["problems"]
        per_model[model] = entry
        problems.extend(f"{model}: {problem}" for problem in entry["problems"])

    # a directory nobody declared means the tree is not this frame
    if score_root.is_dir() and not partial_model:
        for path in sorted(score_root.iterdir()):
            if path.is_dir() and path.name not in seen_dirs:
                problems.append(f"{path.name}: score directory for an undeclared model; the tree "
                                "is not the declared two-model frame")

    ok = not problems
    return ok, {
        "gateKind": "partial-single-model" if partial_model else "two-model-complete",
        "contract": {"scoredTotalPerModel": contract["scoredTotal"],
                     "prerequisiteTotal": contract["prerequisiteTotal"],
                     "categories": sorted(contract["scoredIdsPerCategory"])},
        "perModel": {model: {key: value for key, value in entry.items() if key != "categories"}
                     | {"categoryTotals": {name: found["totalCount"]
                                           for name, found in entry["categories"].items()}}
                     for model, entry in per_model.items()},
        "observedScoredTotal": sum(entry["scoredTotal"] for entry in per_model.values()),
        "prerequisiteScoreFiles": prereq_files,
        "problems": problems,
    }


def verify_binding(project_root, lane_dir: Path = LANE) -> tuple:
    """Ask the official loader which entries the id file really selects.

    This is the only check that proves the 18 frozen ids survive contact with BFCL: the id
    file is written, the loader is imported, and the returned ids are compared with the frozen
    list. It makes no request.

    The path is a trap worth naming: `bfcl_eval._llm_response_generation` imports
    `TEST_IDS_TO_GENERATE_PATH` by value from `eval_config`, and `eval_config` reads
    `BFCL_PROJECT_ROOT` at *its* import time. So the environment variable has to exist before
    the import, and if this process already imported bfcl the module is looking at a
    different file — in that case the path is rebound explicitly and the detail says so,
    because a binding check that reads the wrong file and reports success is the one failure
    mode that matters here.
    """
    _manifest, resolved = load(lane_dir)
    project_root = Path(project_root)
    written = write_id_file(project_root, resolved)
    previous = os.environ.get("BFCL_PROJECT_ROOT")
    os.environ["BFCL_PROJECT_ROOT"] = str(project_root)
    rebound = False
    try:
        try:
            from bfcl_eval import _llm_response_generation as generation
        except Exception as error:  # noqa: BLE001 - any import failure means "cannot check"
            raise LaneError(
                "the official bfcl package is not importable here "
                f"({type(error).__name__}: {error}); the binding check needs the lane's own "
                "environment (.venvs/bench-bfcl) and cannot be faked") from None
        bound = Path(generation.TEST_IDS_TO_GENERATE_PATH)
        if bound != written:
            generation.TEST_IDS_TO_GENERATE_PATH = written
            rebound = True
        categories, entries = generation.get_involved_test_entries(["all"], True)
    finally:
        if previous is None:
            os.environ.pop("BFCL_PROJECT_ROOT", None)
        else:
            os.environ["BFCL_PROJECT_ROOT"] = previous

    scored = {entry["id"] for entry in entries if "prereq" not in entry["id"]}
    prerequisites = {entry["id"] for entry in entries if "prereq" in entry["id"]}
    frozen = {entry for category in resolved["categories"] for entry in category["entryIds"]}
    problems = []
    if scored != frozen:
        problems.append(f"the loader selects {len(scored)} scored ids against {len(frozen)} "
                        f"frozen; missing={sorted(frozen - scored)} "
                        f"extra={sorted(scored - frozen)}")
    declared_prereq = set(selections(resolved)["prerequisites"])
    if prerequisites and prerequisites != declared_prereq:
        problems.append(f"the loader expanded {len(prerequisites)} prerequisite id(s) against "
                        f"{len(declared_prereq)} declared")
    if sorted(categories) != sorted(category["category"] for category in resolved["categories"]):
        problems.append(f"the loader expanded categories {sorted(categories)}")
    return (problems == []), {
        "idFile": str(written),
        "importedAfterEnv": not rebound,
        "scored": len(scored), "prerequisites": len(prerequisites),
        "total": len(entries), "categories": list(categories), "problems": problems,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="BFCL C1 matrix, binding file and commands")
    parser.add_argument("--plan", action="store_true", help="print the 36-cell plan; no request")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--write-ids", metavar="DIR",
                        help="write the id binding file into DIR (a BFCL_PROJECT_ROOT)")
    parser.add_argument("--verify-binding", action="store_true",
                        help="import the official loader and compare its selection with the "
                             "frozen list; needs the bfcl environment")
    parser.add_argument("--project-root", default=None,
                        help="the BFCL_PROJECT_ROOT to use for --verify-binding")
    parser.add_argument("--route-b", action="store_true", help="report route (b)'s gate")
    parser.add_argument("--scoring-contract", action="store_true",
                        help="print what the official score files must contain; no request")
    parser.add_argument("--layout", action="store_true",
                        help="derive the result-file grouping with the official function")
    parser.add_argument("--verify-scoring", action="store_true",
                        help="per-model comparison of the official score files with the contract")
    parser.add_argument("--models", default=None,
                        help="comma-separated lane models to check (default: all declared)")
    parser.add_argument("--partial-model", default=None,
                        help="explicitly narrow mode: check one model only; cannot serve as the "
                             "two-model gate")
    args = parser.parse_args(argv)

    try:
        manifest, resolved = load()
        if args.write_ids:
            path = write_id_file(args.write_ids, resolved)
            print(json.dumps({"idFile": str(path),
                              "categories": list(id_file_payload(resolved))},
                             ensure_ascii=False))
            return 0
        if args.verify_binding:
            root = args.project_root or (REPO_ROOT / "runs" / "bfcl-c1")
            ok, detail = verify_binding(root)
            print(json.dumps(detail, ensure_ascii=False, indent=2))
            return 0 if ok else 1
        if args.scoring_contract:
            print(json.dumps(scoring_contract(resolved), ensure_ascii=False, indent=2))
            return 0
        if args.layout:
            print(json.dumps(result_file_layout(resolved), ensure_ascii=False, indent=2))
            return 0
        if args.verify_scoring:
            root = args.project_root or (REPO_ROOT / "runs" / "bfcl-c1")
            models = [m.strip() for m in args.models.split(",")] if args.models else None
            ok, detail = verify_scoring(root, models=models,
                                        partial_model=args.partial_model)
            print(json.dumps(detail, ensure_ascii=False, indent=2))
            return 0 if ok else 1
        if args.route_b:
            status = route_b_status(manifest)
            print(json.dumps(status, ensure_ascii=False, indent=2))
            return 1  # blocked is not a green
        payload = plan(manifest, resolved)
    except LaneError as error:
        print(f"bfcl-c1: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"bfcl-c1: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"{payload['laneId']}: {payload['cells']} cells via route {payload['route']!r}")
    print(f"  claim: {payload['claim']}")
    print(f"  scoreKind {payload['scoreKind']!r}; "
          f"{payload['prerequisiteCallsPerModel']} prerequisite call(s) per model, billed "
          "and not scored")
    print(f"  {payload['invocations']} generate/evaluate pair(s) cover the "
          f"{payload['cells']} scored cells")
    for model, bucket in payload["byModel"].items():
        print(f"  {model} ({bucket['pool']}): {bucket['cells']} cells, "
              f"{bucket['requests']} request(s)")
    for category, cells in payload["categories"].items():
        print(f"    {category}: {cells} cells")
    print(f"  route b: {payload['routeB']['status']} ({payload['routeB']['gate']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
