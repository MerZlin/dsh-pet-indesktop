# Harbor lane — FrontierHarness Eval v1.0, **blocked**

This lane has no results and may not acquire any on this machine. It is a file instead of an
absence, so the reason survives the conversation that discovered it.

## Why it is blocked

| blocker | evidence taken at C0 |
|---|---|
| no container runtime | `command -v docker podman harbor nerdctl` → all absent; `docker info` cannot run because the CLI does not exist; `wsl.exe` exists but the podman machine is stopped |
| no runtime account | `command -v runta` → absent, and `runta login` is explicitly out of scope (no logins, no outward actions) |
| source conflict | the research note cites `frontier-harness-eval/frontier-harness-eval@v1.1.0` with 5 models and 62 tasks; that repository returns **404**, and `frontier-harness-eval/eval` carries only tag `v1.0` (benchmark v1.0, 30 tasks, Kimi K3) |

The third row is recorded, not resolved. Picking one silently would attribute numbers to a
release nobody can check.

## What *is* pinned, so unblocking is mechanical

| fact | value |
|---|---|
| repository | `frontier-harness-eval/eval` |
| tag | `v1.0` = `e837a70bd6beb4e72eeeda62dd06e3bd34f6cb63` |
| head at C0 | `84a29789534af5b316df642be279c23c84caa2e4` (2026-11-20) |
| scope | 30 tasks (21 Terminal-Bench + 9 DeepSWE), 9 harnesses, 12 configurations, 360 evaluations |
| model | Kimi K3 served by Fireworks — the same model for every published configuration |
| scoring entries | `skills/frontierharness-eval/scripts/{provision-golden-checkpoint.sh,run-trials.sh,normalize-results.mjs,build-report.mjs}` |
| official prereqs | `runta` CLI + login, Harbor and Pier stacks inside a Runta runtime, `jq`, node ≥ 18, provider key stored as a Runta secret |

## The two rules that make a number comparable

- **Kimi K3**, one golden checkpoint, one fresh restore per task, identical vCPU/memory/disk,
  and no formal task executed before the checkpoint is frozen. Otherwise harness effects and
  model effects are inseparable.
- **Infrastructure failures are `infra_invalid`, not task failures.** The published baselines
  did not record their applied egress allowlist, so new runs default to
  `methodology_comparable: false` and take no leaderboard rank. A control run under the same
  policy is the price of comparability.

`bench.json::c1` describes the first task to attempt **when** the blockers clear: one
Terminal-Bench task, one trial, one configuration. Its denominator is 1 and it is not a
FrontierHarness score of any kind.

## Not doing, deliberately

- Running a Windows host task and calling it a Terminal-Bench result: the official environment
  is a Linux container per task, and a host run measures the host.
- Reporting a number under our own models and placing it beside the leaderboard: Kimi K3 is
  the only comparable model, and it is outside both of this project's token pools.
