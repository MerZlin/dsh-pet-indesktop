# τ²-bench lane — text-v1, Chinese cells, local subset

τ² is the conversational arm of the public benchmark work: a tool agent, a simulated user
and a semantic judge in one conversation. Three models are billed per call, which is why
this lane exists next to `bench_ledger.py` rather than inside a shell script.

**A local subset here is not a leaderboard score.** `text.json` defines 18 cells
(6 languages × 3 domains × 50 frozen tasks = 900 calls). This lane runs one Chinese
conversation per arm; the report says `requested-scope` and never "τ² score".

## What is pinned

| fact | value | how it was read |
|---|---|---|
| source | `sierra-research/tau2-bench` @ `989d3285ae669e49503324bdb9981bf14fccedeb` (tag `v2.0.0`) | `git log -1` in the checkout |
| not PyPI | PyPI `tau2` is **4.0.1**, requires-python `>=3.8` — a different project | `https://pypi.org/pypi/tau2/json` |
| benchmark | `text-v1`, revision `regional-release-data-v16`, 18 cells, 900 calls at one trial | `data/tau2/benchmarks/text.json`, `tau2 benchmarks list` |
| task subsets | `airline_50` / `retail_50` / `telecom_50`, 50 tasks each, sha256 recorded in `bench.json` | same manifest |
| scoring | `tau2 run`, `tau2 run-pass3`, `tau2 evaluate-trajs`; reward from each task's `reward_basis` | `docs/running-the-benchmark.md`, `src/tau2/cli.py` at the pinned commit |
| deps | `lock/requirements.in` → `lock/requirements.lock` (82 pins, `uv pip freeze`) | the installed environment |

## Two Windows facts that change the verdict

1. **Line endings.** The subset digests are over bytes. A `core.autocrlf=true` checkout
   (this machine's Git default, and the repo ships no `.gitattributes`) rewrites the subset
   files to CRLF — measured 74 of 74 line endings — and `tau2 tasks verify` then fails with
   `frozen subset airline_50 changed` while `git status` calls the tree clean. With
   `git config core.autocrlf false` plus a re-materialised working tree, the digest matches
   the manifest and `tasks verify` exits 0.
2. **`tau2 benchmarks pin` writes.** On Windows it rewrote
   `data/tau2/benchmarks/text.json` with CRLF (111 of 111 lines, JSON semantics unchanged).
   The pinned blob had to be restored with `git checkout --`. Treat `pin` as a
   write-on-Linux verb; on Windows verify with `tasks verify` and read `benchmarks list`.

Both are recorded in `bench.json::official.data.windowsCheckoutRule` and
`recordedAtC0.observedHazards`, so the next reader does not rediscover them.

## What ran at C0 (zero requests, zero keys)

```bash
cd D:/dsh-pet-4.5/.venvs/bench-src/tau2-bench
D:/dsh-pet-4.5/.venvs/bench/Scripts/tau2.exe check-data                 # exit 0
D:/dsh-pet-4.5/.venvs/bench/Scripts/tau2.exe benchmarks list            # text-v1, v16, 18 cells
D:/dsh-pet-4.5/.venvs/bench/Scripts/tau2.exe tasks verify               # exit 0
D:/dsh-pet-4.5/.venvs/bench/Scripts/tau2.exe benchmarks pin text        # exit 0 (rewrites on Windows)
D:/dsh-pet-4.5/.venvs/bench/Scripts/tau2.exe run --benchmark text \
    --agent-llm gpt-4.1 --save-to bench-c0-dryrun --dry-run             # exit 0, prints the 900-call frame
```

`--dry-run` is the benchmark's own switch: it prints the frame and writes nothing. It is
not our re-implementation of a plan table.

## What C1 does, and what it may not claim

The task is **literal**: `--task-ids 0`, the first entry of `airline_50`, frozen in
`bench.json::c1.frozenTask` with the subset's sha256, the task document's own sha256 (and the
algorithm used to compute it), and upstream's frame digest. No lookup happens at execution
time, so the denominator cannot move after the first request.

Three roles are billed, and each one names its model and the pool it is charged to:

| role | flag | model | pool | shipped default it replaces |
|---|---|---|---|---|
| agent | `--agent-llm` | per arm (`ds/deepseek-flash`, `gpt-6.2-sol`) | `ds` / `gpt-sol` | `gpt-4.1-2025-04-14` (or the arm's model) |
| simulator | `--user-llm` | `ds/deepseek-flash` | `ds` | `gpt-4.1-2025-04-14` |
| judge | `--communicate-judge` | `ds/deepseek-flash` | `ds` | `gpt-5.5` |

Both defaults were read from a `--dry-run` resolved config and from `src/tau2/config.py`
(`DEFAULT_LLM_USER`, `DEFAULT_SEMANTIC_COMMUNICATE_MODEL`), not assumed. Two defaults are
deliberately never called: the review model (`claude-opus-4-5`) because `--auto-review` stays
off, and the NL-assertion judge (`gpt-5.4-mini-2026-03-17`) because task `0`'s reward basis is
`DB` + `COMMUNICATE` only.

**One credential, three roles.** With the DS arm, agent, simulator and judge all run on the DS
key, so they merge under the DS 500M cap — but they stay three ledger roles, because one
number for three roles hides which one grew. With the GPT sol arm only the agent is on the
GPT cap (100M, shared with 6.1 sol); the other two stay on DS. `--plan` prints this split.

```bash
cd D:/dsh-pet-4.5/worktrees/harness-4.5
PY=D:/dsh-pet-4.5/.venvs/bench/Scripts/python.exe
$PY eval/lanes/tau2/run_c1.py --plan     # both arms, three roles, pools; 0 requests
$PY eval/lanes/tau2/run_c1.py --check    # exit 1 on a contradictory plan
$PY eval/lanes/tau2/run_c1.py --plan --json | jq '.arms[0].command'
```

The emitted command is the **dry run** of each arm; the real one is the same line without
`--dry-run`, wrapped in `provider_env.py` so the key lives only in the child's environment.
Reward comes from τ²'s evaluator (`tau2 evaluate-trajs <results.json> --fresh-tasks`), never
recomputed here.

What `--dry-run` proves is worth stating precisely: that the command parses, that the frozen
id resolves to exactly one task, and that the three role flags carry the models above. It does
**not** prove that a model string reaches the intended endpoint — that is a first-call
observation, and C1 must record it rather than assume it.
