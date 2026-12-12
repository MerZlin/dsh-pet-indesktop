# BFCL lane — V4, six category groups, local subset

BFCL is the tool-calling arm: 400 `simple_python` entries, 200 each of `multiple` /
`parallel` / the multi-turn families, a `memory` file shared by three backends, and two
web-search categories. This lane fixes 6 groups × 3 entries × 2 models = **36 cells**.

**36 cells is not a BFCL score.** The published figure is an overall accuracy over the whole
category set with BFCL V4's weights (Live 10 / Non-Live 10 / Irrelevance 10 / Multi-Turn 30 /
Agentic 40). This lane reports `requested-scope` and says so in every report.

## What is pinned

| fact | value | how it was read |
|---|---|---|
| version | BFCL **V4** (`VERSION_PREFIX = "BFCL_v4"`) | `bfcl_eval/constants/category_mapping.py` at the pinned commit |
| source | `ShishirPatil/gorilla` @ `6ea57973c7a6097fd7c5915698c54c17c5b1b6c8`, path `berkeley-function-call-leaderboard` | GitHub API |
| wheel | `bfcl-eval==2026.3.23` | `https://pypi.org/pypi/bfcl-eval/json` |
| the commit is the pin | `bfcl version` prints "rely on the commit hash for reproducibility" | its own source |
| data | bundled in the wheel as `bfcl_eval/data/BFCL_v4_*.json`, JSONL | the installed wheel |
| scoring | `bfcl evaluate --model … --test-category … [--result-dir] [--score-dir] [--partial-eval]` | `bfcl evaluate --help` |
| checks | AST checker (single-turn), state + response checker (multi-turn) | official code; nothing re-implemented here |
| deps | `lock/requirements.in` → `lock/requirements.lock` (134 pins) | the installed environment |

`resolved-ids.json` holds the 18 frozen entry ids with the sha256 of each source data file —
read at C0, not derived later.

## Two defects in the pinned release, both documented rather than papered over

1. **The CLI does not import from a clean install.** `qwen-agent` (a declared dependency)
   imports `soundfile` without depending on it, so every `bfcl` subcommand dies with
   `ModuleNotFoundError: No module named 'soundfile'` before argparse runs. Fixed by
   installing `soundfile`, recorded in `lock/requirements.in` with the reason.
2. **`bfcl version` is broken.** `__main__.py` asks for distribution `bfcl` while the wheel
   is named `bfcl-eval`, so it raises `PackageNotFoundError`. Scoring subcommands are
   unaffected; `bfcl test-categories` and `bfcl evaluate --help` were exercised at C0.

`numpy==1.26.4` (pinned upstream) has no cp313 wheel and is compiled from source here
(~2m47s first time, cached afterwards). That is a build cost, not a blocker — but it is why
this lane gets its own venv (`.venvs/bench-bfcl`) instead of sharing τ²'s.

## What ran at C0 (zero requests, zero keys)

```bash
uv pip install bfcl-eval==2026.3.23            # into D:/dsh-pet-4.5/.venvs/bench-bfcl
D:/dsh-pet-4.5/.venvs/bench-bfcl/Scripts/bfcl.exe test-categories   # 11 collection groups
D:/dsh-pet-4.5/.venvs/bench-bfcl/Scripts/bfcl.exe evaluate --help   # the scoring surface
```

No entry has been generated and no score exists. The frame is declared; the results are not.

## The gap C1 has to answer out loud

`bfcl evaluate` scores BFCL's **own** result files
(`result/<model>/<general_category>/<category>.json`, produced by `bfcl generate`). There are
two routes and they measure different things:

- **(a) Let `bfcl generate` drive the model.** Official numbers, official prompts, official
  request shape — but the harness under test is BFCL's, not ours. This is a model profile.
- **(b) Make our harness emit BFCL's result JSON.** Measures *our* tool calling, needs an
  adapter that does not exist yet, and its own verification (a malformed adapter scores as a
  model failure, which is the worst kind of wrong).

C1 takes route (a) to establish the profile, and route (b) stays the C2 prerequisite. A
report that does not name the route is not describing a measurement.

## Running C1

The frame is executable as written; nothing below is a sketch.

```bash
cd D:/dsh-pet-4.5/worktrees/harness-4.5
PY=D:/dsh-pet-4.5/.venvs/bench-bfcl/Scripts/python.exe

# 0 requests: the matrix, the twelve command pairs, the prerequisite bill, route (b)'s state
$PY eval/lanes/bfcl/run_c1.py --plan

# the binding file the official loader reads, written into a run directory
BFCL_PROJECT_ROOT=D:/dsh-pet-4.5/runs/bfcl-c1   $PY eval/lanes/bfcl/run_c1.py --write-ids D:/dsh-pet-4.5/runs/bfcl-c1

# 0 requests: ask the official loader which ids it really selects
$PY eval/lanes/bfcl/run_c1.py --verify-binding     --project-root D:/dsh-pet-4.5/runs/bfcl-c1-binding
```

`--verify-binding` is the check the C0 review asked for. Its output at C0, against the pinned
wheel:

```json
{"importedAfterEnv": true, "scored": 18, "prerequisites": 10, "total": 28,
 "categories": ["simple_python", "multiple", "parallel", "multi_turn_base",
                "multi_turn_miss_func", "memory_kv"], "problems": []}
```

Without the `bfcl` package the same command exits `2` and says so — a binding check that
passes when nothing was checked would be worse than no check.

### What the 36 cells are, and what the 12 invocations are

A **cell** is one scored entry under one model: 6 categories × 3 entries × 2 models = 36. A
`bfcl generate` **invocation** covers a whole category from the id file, so twelve pairs
(2 models × 6 categories) produce the 36 cells. `--plan` prints both numbers so they cannot be
confused for each other, and the ledger divides by 36.

`--run-ids` is what binds the ids: with it, BFCL takes both the categories and the entries
from `test_case_ids_to_generate.json` under `BFCL_PROJECT_ROOT` and ignores `--test-category`
for selection (`_llm_response_generation.py::get_involved_test_entries`). That variable is why
the id file, results and scores all live in the run directory instead of site-packages.

**Memory is not free.** `memory_kv` entries depend on ten prerequisite conversations, which
are billed and not scored: 28 requests per model, 36 scored cells. The prerequisites are
listed in `resolved-ids.json::prerequisites` and recorded in the ledger on the memory cell
they serve with `phase: "prereq"`.

### The score denominator is 18, and that was measured — not inferred from an id

C1 selects 18 scored ids **and** 10 memory prerequisites in one official call, so the fair
question Astra asked is: does the evaluator score 18 or 28? The answer is 18, and it comes from
the package's own code plus a fixture run of its own entry point (0 model requests):

| step | code location | what it settles |
|---|---|---|
| prompt loading | `eval_runner.evaluate_task(..., include_prereq=False)` | prerequisites are never in the scored prompt list |
| file skip | `eval_runner.runner` → `is_memory_prereq(category) → continue` | a `*_prereq*` result file is not evaluated at all |
| write grouping | `BaseHandler.write` → `extract_test_category_from_id(id)` | a prerequisite id is written to `BFCL_v4_memory_kv_prereq_result.json`, not to the scored file |
| denominator | `save_eval_results` → `total_count = len(model_result)` | the score denominator is the row count of the scored file |

`run_c1.py --layout` derives the result-file layout with that same official function — it is
not this lane's guess — giving seven files: six scored (3 rows each = 18) and one prerequisite
file (10 rows). Three commands exercise it, all offline:

```bash
$PY eval/lanes/bfcl/run_c1.py --scoring-contract   # 18 scored, 10 billed, 1 forbidden score file
$PY eval/lanes/bfcl/run_c1.py --layout             # seven result files, from the official function
$PY eval/lanes/bfcl/run_c1.py --verify-scoring --project-root <run>   # after `bfcl evaluate`
```

`--verify-scoring` reads the official score files (`BFCL_v4_<category>_score.json`, header row
+ one row per scored entry) and compares them with the declared contract: `total_count` 3 per
category, 18 per model, and **no** `*_prereq_score.json`. A mismatch is exit 1; the score is
never filtered down to fit the manifest.

The negative control matters as much as the positive one. Putting the 10 prerequisite rows
**into** the scored file makes the official evaluator abort:

```
AssertionError: The length of the model result (13) does not match the length of the prompt (3)
```

So a quiet 28-denominator is not a reachable state — it is 18, or the run fails. If a future
BFCL release ever scores prerequisites, `bench.json::c1.ifItEverDiffers` states the rule: the
frame is re-declared *before* a run, or the three memory cells are reported blocked with their
own ex-ante denominator. The 36-cell / 28-request facts stay on the record either way.

### Route (a) measures a model, route (b) would measure us

`--plan` prints `claim: model-profile-under-official-bfcl-harness`. Route (a) has `bfcl
generate` do the inference, so the number describes **a model under BFCL's harness**. It is
not a `pet-harness` score and no report may call it one.

Route (b) — our harness answering BFCL entries so the official checkers grade *our* turn — is
now implemented, in **prompting mode only**:

```bash
$PY eval/lanes/bfcl/harness_route.py --entry simple_python_0 --category simple_python     --scripted-answer '[calculate_triangle_area(base=10, height=5, unit="units")]' --out <dir>
```

`pet-harness run` receives BFCL's function documents and question as its task, writes its answer
with its own `fs.write` tool, and the turn must end `completed` / `verified` with a recorded
usage before the adapter writes a BFCL result row. The harness's *production* tools are offered,
not BFCL's functions as native tools — the kernel has no way to inject a caller's function
schema (`--test-tools` adds only `test.sleep`) — so the number is a **prompting-mode harness
profile** and calling it function-calling would misdescribe both sides. See
`D:/dsh-pet-4.5/evidence/45/BFCL-HARNESS-ADAPTER-2026-11-23.md`.

An FC-mode route still needs a kernel interface, and a paid pairing run still needs controller
plus Astra approval; `run_c1.py --route-b` reports those two remaining items.

### The per-cell record C1 must write

For each of the 36 cells: `cellId` (`category::entryId::model`), `route`, the official score
file that judged it, and one ledger entry per call with `role: agent`, `pool` from
`c1.modelPools`. A cell that could not run is recorded `blocked` and stays in the denominator.
