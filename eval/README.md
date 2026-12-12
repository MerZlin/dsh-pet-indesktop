# `eval/` — the harness evaluation assets

Everything H0 proved lives here in a form that can be run again. The rule this directory
exists to enforce is short: **a verdict is only worth what its pins are worth**, so there
is one digest implementation, one spec model and one entry point, and a pin that no longer
matches is a failure rather than a re-run.

## The four commands (authoritative)

Run all of them from the workspace root, `D:/dsh-pet-4.5/worktrees/harness-4.5`.
`xtask` only parses and routes; the judges are Python and are not duplicated in Rust.

| command | what it proves | spends | needs | exit 0 means |
|---|---|---|---|---|
| `eval validate` | every spec the manifest names is readable and every pin it states still matches the bytes on disk | nothing: no process, no request, no write | — | nothing drifted, and no suite's declared cell count disagrees with what it globbed |
| `eval selftest` | a suite's fixtures, local servers and fixtures-only judges | local processes only | `--suite`, `--out` | every planned cell/case passed |
| `eval run` | a **real turn**: the product's `pet-harness` spawned against a named provider, graded by a verifier that runs after it exits | model requests (the shipped profile answers from a loopback script: 0 real calls) | `--suite`, `--out`, `--profile`, `--budget-requests`, `--wall-clock-ms` | every planned cell passed **and** the ending matched what the sample was declared to be for |
| `eval compare` | compare every cell and retain the statistical verdict; optionally account for explicit deterministic improvements | nothing | `--left`, `--right`, optional `--expected-improvements` | statistical pass, or all candidate cells pass and every fail→pass difference exactly matches a ledger pinned to the historical scoreboard SHA-256 |

Exit codes for all four: `0` it held, `1` it did not hold, `2` it could not run as asked.
`run` prints a **reason code** on stdout for the `2` case (`profile-required`,
`profile-unknown`, `profile-invalid`, `budget-required`, `wall-clock-required`,
`suite-mode-unsupported`, `suite-unknown`), so a caller never has to parse a sentence.
Any command prints `binary-path-invalid` when `PET_HARNESS_BIN` is set to something that is
not an executable file — see "Which build" below.
`PET_EVAL_PYTHON` picks the interpreter.

## The reliability gate (fifth command, Python entry point)

`eval.reliability` answers the question neither `compare` nor `paired` answers: **does this
system do the task every time**, not "did it ever". It reads a `paired-result.json` and
reports both numbers with the denominators stated:

```bash
python -m eval.reliability --result eval-out/paired-result.json --k 3 \
    --min-pass-k 0.80 --min-chains 3 --max-error-rate 0.25 --max-infra-share 0.10
```

| number | what it is | which way it moves |
|---|---|---|
| `Pass@k` | chance at least one of `k` runs passes, `1 − C(n−c,k)/C(n,k)` | rises as you watch — a capability number |
| `Pass^k` | chance **all** `k` consecutive runs pass, `C(c,k)/C(n,k)` | falls as `k` grows — the number a user experiences |
| guardrails | error rate, infra share per task, p95 wall clock, mean cost | ceilings, each declared by the caller |

Rules it refuses to break (each one is a test in `eval/tests/test_reliability.py`): every
judged run counts and no retry leaves the denominator; `exhausted` counts against `Pass^k`
and is reported separately from `failed`; `infra` runs are excluded from the verdict and a
task whose runs were mostly broken fails on its own ceiling; a task with fewer runs than `k`
is `insufficient`, which **fails** the gate rather than shrinking it; an outcome this build
does not recognise is never a pass; a missing guardrail reading is a failure, not a skip;
and a gate with no declared threshold exits `2` instead of choosing a number for you.

Exit codes match the four above. `.github/workflows/eval.yml` runs the analyzer tests on
every push and the threshold gate on demand (a lane that spends model requests cannot be a
merge condition, but the gate code is the same either way).

## The stage gate's evidence package (`eval.manifest`)

Stages one to six each need the same eight facts before a promotion can be argued: which
run, against which version of the acceptance spec, over which initial tree, with which
event stream, judged by which independent verifier, ending how, with which resource
samples, and with what the user actually saw. Those facts used to live in four places that
never met — the Rust integration tests, the product pytest, a manual live acceptance and
prose in a report — so "stage 3 is green" was assembled by hand. One `run-manifest.json`
now names all eight and pins every file behind them, and `eval.manifest check` compares the
manifest with the evidence:

```bash
python -m eval.manifest check --manifest runs/<runId> [--root <dir>] [--out report.json]
```

| field | what it states | checked by |
|---|---|---|
| `manifestVersion` | `run-manifest-1` | exactly this string, or the manifest is refused whole |
| `stage` | which gate the package is evidence for | present and non-empty. **Not** an enum: the stage ids belong to the stage-gate plan, and a list here would reject a correct manifest the day that plan renames them |
| `runId` | the run's identity | must equal the name of the directory the manifest sits in — the second witness that this evidence is this run's |
| `acceptance` | `specId`, `specVersion`, `path`, `sha256` | the spec file exists in the run directory and hashes to the pin |
| `initialFingerprint` | `digest`, `digestVersion`, `scope` | re-derived with `core`'s one digest over `<root>/<scope>`; a tree that moved since the run is refused |
| `events` | `path`, `sha256`, `count` | file present, digest equal, non-blank line count equal to `count` |
| `independentVerification` | `path`, `sha256`, `verdict`, `command` | file present, digest equal, output non-empty, `verdict` is `pass` (not an unknown spelling, not `fail`) |
| `resources` | `path`, `sha256`, `sampleCount` | as `events`, with `sampleCount` |
| `userVisibleEvents` | `path`, `sha256`, `count` | as `events` |
| `terminalState` | how the turn ended | one of the contract's five endings (`contracts/events.schema.json`), and promotable only if it is `completed` |

Two failure classes, two exit codes. Anything decided from the manifest's own text — a
missing field, an empty one, an unknown key, a wrong version, an artifact from another run
directory, an ending that is not `completed` — exits `2`, because editing the manifest is
the whole fix. Anything decided from the bytes on disk — a file that is not there, a digest
that does not match, a stream whose length disagrees with its declared count, an empty
verification output, a tree that moved — exits `1`. `0` is both held, and it is the only
pass. A missing field is named by its path (`events.count: missing`), never filled in from
a sibling, an environment variable or an earlier run; `{}` exits `2` with all ten required
fields listed.

`--root` is what `initialFingerprint.scope` is relative to and defaults to this repository.
It exists so a test can fingerprint a two-file tree instead of hashing the checkout.

Deliberately **not** done in this batch, and why: wiring `check` into `.github/workflows/`
and adding a sibling that *writes* a manifest out of a finished run. The validator is worth
having on its own — a hand-written package for stage 3 or 4 can be checked today — while a
workflow that ran before anything produces such a manifest would only be a red job about a
missing feature. `eval/manifest.py` and `eval/tests/test_manifest.py` are the two files;
nothing else imports them yet.

### Shortest path for someone new (about two minutes)

```bash
cd D:/dsh-pet-4.5/worktrees/harness-4.5

# a. Did anything drift? If this prints problems, stop: the tree is no longer the tree the
#    verdicts belong to, and everything after it describes something else.
python -m eval.cli validate --manifest eval/suites/release45.json

# b. What does a cell look like? Deterministic, ~3 minutes, no provider.
python -m eval.cli selftest --suite gate-h0b --out runs/hello/gate-h0b

# c. What does a *turn* look like? About 15 seconds, no key, no real model.
python -m eval.cli run --suite real-smoke-pass --profile local-scripted \
    --budget-requests 4 --wall-clock-ms 120000 --out runs/hello/real-pass
#    cells[0].tapRequests      the requests the tap counted (not the product's own claim)
#    cells[0].verifierVerdict  the verdict of the process that ran after the harness exited
#    runs/hello/real-pass/real-smoke-pass/answer/bundle.json   all of the above, on disk

# d. Only then plug in a real endpoint: copy eval/profiles/local-scripted.json, set
#    provider / baseUrl / model / credentialEnv, set endpointMode to "proxy", export the
#    variable named in credentialEnv, and repeat (c) with --profile <that file>.
```

`runs/hello/real-pass/result.json` is where the denominator lives: `planned` is what the
suite promised, and a short run fails instead of reporting the cells it managed to run.

## Command lines

```bash
cd D:/dsh-pet-4.5/worktrees/harness-4.5

# 1. Every spec the manifest names, every pin re-read from disk. Stale = exit 1.
cargo run -p xtask -- eval validate --manifest eval/suites/release45.json

# 2. Run a suite with fixtures and local servers only. No real provider call.
cargo run -p xtask -- eval selftest --suite gate-h0b --out runs/<label>/gate-h0b

# 3. One real turn, under a stated ceiling, against a named profile.
cargo run -p xtask -- eval run --suite real-smoke-pass --profile local-scripted --budget-requests 4 --wall-clock-ms 120000 --surface cli --out runs/<label>/real-pass

# 4. Diff two runs, or a run against a historical scoreboard (read-only input).
cargo run -p xtask -- eval compare \
    --left  D:/dsh-pet-4.5/evidence/45/h0b/scoreboard-ALL.json \
    --right runs/<label>/gate-h0b
```

The two `cargo` and two `python -m` spellings are the same program: `xtask` execs
`python -m eval.cli` in the workspace root, so nothing about a pin check depends on which
door it came through.

Module map:

| file | what it owns |
|---|---|
| `core.py` | bytes, trees, **the one digest**, pins (`pin_record` / `check_pin`) |
| `harness_identity.py` | **which build**: the `PET_HARNESS_BIN` entry, the canonical default, and the one answer every lane, pin, spec builder and scoreboard asks for |
| `legacy.py` | the frozen digest versions and what each one got wrong |
| `spec.py` | one spec model; both dialects normalise into it at the import boundary |
| `verify.py` | cell statuses, denominators, `compare` |
| `bundle.py` | run bundles (spec copies + judge identity) and read-only legacy import |
| `manifest.py` | the stage gate's evidence package: the eight facts one run must state, and `python -m eval.manifest check` to compare them with the files they name |
| `runner.py` | suite execution, real exit codes, `--out` never overwritten |
| `cli.py` | `validate` / `selftest` / `run` / `compare` |
| `profile.py` | where `run` gets its endpoint: one file per provider, the adapter passed through verbatim, a credential only by environment-variable *name* |
| `profiles/*.json` | the profiles themselves. `local-scripted.json` answers from a loopback script (0 real calls); `paired.json` is the **two-arm** profile a paired comparison reads: `systems.baseline` / `systems.candidate`, one launch each, `installed: false` for an arm this machine does not have |
| `paired.py` | the two-system comparison: interleaved schedule, per-arm isolation + canary, one external verifier, ceilings as `exhausted`, cost `unknown` rather than 0. Reads its arms from `profile`, its grader from `grading` |
| `grading/` | the external grader's surface: `README.md` (the contract: three argv facts, three verdict fields, what the runner records when the verdict is unusable), `manifest.json` (which verifier, its argv template, its timeout), `verifiers/criteria_lines.py` (a deterministic example that really grades) |
| `pool.py` | where the migrated lanes and their fixtures are |
| `suites/*.json` | one file per gate id, plus `release45.json` (the manifest) |
| `lanes/*` | the migrated H0 lanes, byte-faithful except where noted below |
| `lanes/real/*` | the `eval run` samples: `make_specs.py` (generates specs + pins), `verify_sample.py` (the independent verifier for the exact-bytes sample), `verify_autonomy.py` (the independent verifier for the autonomy samples: placeholders, computed content, and "nobody was asked" read from the durable ledger), `run_one.py` (the adapter that states the budget and judges the bundle) |
| `lanes/bfcl/*` | the BFCL V4 lane: `bench.json` (pin, category groups, official `generate`/`evaluate` entries, the 36-cell C1 frame, route (a)/(b)), `resolved-ids.json` (the 18 frozen entry ids with the sha256 of each source data file, plus the memory prerequisites that are billed and not scored), `run_c1.py` (the matrix, the `test_case_ids_to_generate.json` binding file, the twelve official command pairs, and `--verify-binding`, which asks the official loader which ids it really selects), `lock/` (134 pins) |
| `lanes/tau2/*` | the τ² text-v1 lane: `bench.json` (commit + data revision + frozen task `0` with its document digest, the three billed roles with their pools, C1 arms), `run_c1.py` (`--plan` prints both arms with `--agent-llm` / `--user-llm` / `--communicate-judge` and the pool each role is charged to; `--check` fails a contradictory plan), `lock/` (82 pins) |
| `lanes/harbor/*` | the FrontierHarness lane, **blocked**: no container runtime and no Runta account on this machine. `bench.json` names the v1.0 pin, the three blockers with their evidence, and the source conflict between the research note and the published release |
| `tools/bench_ledger.py` | the three-role token ledger for the public benchmarks: `agent`/`simulator`/`judge` counted separately, the user's hard caps (DS 500M, GPT 6.2/6.1 sol 100M combined) enforced **before** a charge lands, budgets as ceilings rather than targets, the four-state failure split (`scored`/`task-failed`/`infra-failed`/`blocked`), a fixed denominator that cannot be recomputed from what finished, and `--plan`/`--check` with exit `0`/`1`/`2` |
| `tools/provider_env.py` | the one file that touches a credential: it reads a provider from the user's public `~/.kimi-code/config.toml` and puts the value into a child's environment only. It prints names, hosts and `secretPresent`, never a key, and `--check` writes nothing |
| `tools/*` | how the tree was built: copy, adapt, converge, re-pin, sync; `unpin.py` reverses a recorded re-pin |
| `tests/` | pytest: the digest contract, the validate contract, the denominator rule, the run contract |
| `legacy19-ledger.json` | the 19 legacy design-gap IDs from `H0-ASTRA-CURRENT-AND-NEXT-2026-11-16.md` §B.1, one line each: mapping, status, the spec glob and the files that back it. `statusDefinitions` says what `implemented` had to point at before it was allowed; `byteBinding` says which binary each green belongs to |

## Which build: `PET_HARNESS_BIN`

The build every gate grades is a *slot*, and the slot has one entry point:

```bash
export PET_HARNESS_BIN=/abs/path/to/pet-harness.exe     # or a path relative to the cwd
python -m eval.cli validate --manifest eval/suites/release45.json | jq .binaryEntry
```

`eval/harness_identity.py` is the only implementation. Every reader — `run`, `selftest`,
`validate`, `repin.py`, the lane scoreboards, the spec builders — asks it, so a runner
cannot spawn one build while a pin describes another.

- **Unset, empty or whitespace** means the canonical default
  (`target/debug/pet-harness.exe`), byte for byte what it always was.
- **Set** redirects the **slot and nothing else**: the default path, plus any caller that
  declares that same path (a lane's own default, a spec's `surface.binary`, a pin's
  `source`). A caller that names a *different* binary keeps it — the entry never hijacks a
  spec that pins a copy.
- It must exist, be a file, and be executable (Windows: `.exe` carrying an `MZ` header, or
  `.com`/`.bat`/`.cmd`; elsewhere `os.access(X_OK)`). Otherwise every command exits `2` with
  reason `binary-path-invalid`, a one-line cause, and nothing else out of the environment.
- `identity()` adds `declaredPath` / `resolvedBy` when the slot was redirected, so a bundle
  or a scoreboard answers "graded against which build, and why that one?" on its own.
- `H0B_HARNESS` (the two h0b probes' hand-run override) still wins over the entry.

Why an entry and not just a rebuild: on 2026-11-23 the user's own `serve` holds
`target/debug/pet-harness.exe` open, so a build cannot be linked into that path at all. The
entry lets a reviewed build be graded from wherever it lives, without copying anything over
the running file.

## What was migrated, and what was not

Migrated (1158 files, ~15.96 MB):

| lane | origin | what came | runs left behind |
|---|---|---|---|
| `lanes/h0b` | `evidence/45/h0b` | `*.py`, `probes/`, `fixture/`, `red/`, `specs/` (67 specs) | `evidence/`, `evidence-w5a/`, `run-all.log`, `scoreboard-*.json` |
| `lanes/common` | `evidence/45/h0c/common` | `fxlib.py`, `h0c_spec.py`, `h0c_checks.py`, `imgprobe.py`, `ooxml.py`, `bundle45.py` | — |
| `lanes/fx1` | `evidence/45/h0c/fx1` | scripts, `prep/`, `specs/` (47), `scenario-specs/` (12), `t01..t03/` | `cells/`, `runs/`, `runs-earlier/`, `dryrun/`, `scoreboard.json` |
| `lanes/fx2` | `evidence/45/h0c/fx2` | scripts, `t04..t06/` (9 specs, fixtures, artifacts) | `evidence/` |
| `lanes/fx3` | `evidence/45/h0c/fx3` | scripts, `lib/`, `fixturegen/`, `specs/` (12), `verify/`, `fixtures/`, `probes/` | `runs/` (30 MB), `evidence/`, `.tmp/` |
| `lanes/fx4` | `evidence/45/h0c/fx4` | scripts, `runners/`, `verifiers/`, `specs/` (13), `schema/`, `fixtures/`, `bundles/` | `runs/` (52 MB), `evidence/` |

Nothing was moved or deleted in `evidence/45`. Historical raw runs stay there: they are
the record, and a report that moves its own receipts cannot be checked. Baselines for
`eval compare` are read from `evidence/` by path — `bundle.import_legacy` opens a
scoreboard read-only and never writes it.

`eval/PROVENANCE.json` is the pointer for every migrated file: `origin` (the evidence
path), `migrated` (its path here), `sha256` of the **origin** bytes, and how many path
references were rewritten in it. To re-derive: `sha256_file(origin)` must equal the
recorded value, and the migrated file must equal the origin except for the prefixes in
`tools/migrate_assets.py::REWRITES`.

Two deliberate edits to migrated code, both mechanical and both auditable:

1. **Path depth** (`tools/adapt_lane_paths.py`, 18 files). Under `evidence/45/h0c/` a lane
   sat one level below the shared library; under `eval/lanes/` the two are siblings.
   `_h0c_root()` and the `h0b` import paths were rewritten; nothing else changed.
2. **One judge** (`tools/rewire_core.py`, 4 files). `h0b_core.tree_fingerprint`,
   `h0c_spec.tree_fingerprint`, `fxlib.tree_digest` and `fx3/lib/util.tree_fingerprint`
   now delegate to `eval.core.tree_digest`, each naming the version its existing pins were
   written in. Their behaviour is unchanged: `h0b-tree-0` reproduces `h0b_core` on 56 of 56
   fixture trees, `eval-tree-1` reproduces `fxlib.tree_digest` on 56 of 56, and
   `fx3-tree-0` reproduces `util.tree_fingerprint` on every directory.

**Payloads are copied byte for byte** — fixtures, seeds, `pristine/`, `live/`, `expected/`,
`bundles/`, `TASK.md`. A fixture records hashes of its own files (`controls.json` pins the
artifact a verifier must find untouched), so rewriting a path inside a payload would
invalidate a hash recorded next to it and fail a sample for a reason that has nothing to
do with the product. Only metadata that *points at* a payload is rewritten.

## The one judge, and the bug it fixes

Historical H0 had four copies of "hash this tree" and they disagree:

```
h0b_core.tree_fingerprint      sorted(root.rglob("*"))   -> sorts Path objects
h0c_spec.tree_fingerprint      same text, same defect
fxlib.tree_digest              sorted(rows of (path, hash)) -> sorts strings
fx3/lib/util.tree_fingerprint  sorted strings, rows spelled `path\0hex` (no prefix)
```

`sorted(Path)` on Windows compares **norm-case** — case-insensitively, with backslashes —
while everywhere else it compares the raw string. So the same tree hashes differently
depending on the machine that wrote the pin. Measured over the 52 distinct fixture trees
the shipped suites name: **33 hash differently under the two collations**, and the reason is
always the same one — `TASK.md` sorts after `data/…` on Windows and before it elsewhere. Row
*content* is identical on all 52 (`core.row_map`); only the order moves. A pin is therefore
not a statement about bytes but about the machine, which is exactly what the old
docstrings claimed it was not.

`eval/core.py` fixes it by fixing the order: relative POSIX paths sorted as UTF-8 bytes.

| version | status | what it is |
|---|---|---|
| `eval-tree-1` | canonical | byte-order paths, rows `path\0sha256:<hex>`, build output excluded |
| `h0b-tree-0` | frozen | same rows, Windows norm-case order (emulated, so it is reproducible on any OS) |
| `fx3-tree-0` | frozen | canonical order, rows `path\0<hex>` without the prefix |

A frozen version is readable so old evidence stays checkable; it is not an option new work
may choose (`eval pin` refuses it, and `validate` reports how much of the corpus still
speaks a legacy dialect). Every suite declares `pinVersion`, and `spec.pins()` asks the
same question of every dialect.

Three more pin defects the migration surfaced, all fixed by `spec.pins()` covering what the
lanes actually pin:

- `oracle.fingerprints` (a map keyed by path) and `oracle.sources` (a list) are pins too;
  checking only `oracle.fingerprint` declared a tree clean while the tree actually graded
  was not. FX1 T02/T03 and FX2 grade against hidden trees named this way.
- `surface.taskFingerprint` / `scriptFingerprint` are file pins. Naming pins one by one is
  how a lane grows a pin the judge does not check.
- Path-valued JSON **keys** had to be rewritten along with values, or the spec checked the
  archive path against a digest taken from the migrated one.

## `eval run`: what a real turn proves, and what it does not

`run` is the only command that spawns the product. One suite in this mode does:

1. load the suite's `realSample` block: which spec, and what the sample is *for*
   (`expect`: which ending, which verifier verdict, how many requests at most);
2. clamp the spec's own budgets down to `--budget-requests` / `--wall-clock-ms` — never up,
   and record both numbers, because "the gate said one request" and "the sample was small"
   are different facts;
3. hand the one real-turn driver (`lanes/fx1/run_scenario.py`) a cell, a store, a workspace,
   a baseline, a request tap and the profile's declaration;
4. run the sample's verifier **after** the harness process is gone, as its own process;
5. judge the bundle against step 1 and write `scoreboard.json`, which `runner.py` then counts
   with the same denominator rule as every other suite.

Three things follow from that ordering, and each is what makes the verdict worth something:

- **The request count is the tap's.** A loopback HTTP server sits between the harness and the
  endpoint and timestamps every arrival; the product's own `modelCalls` is recorded beside it.
  A run against a real endpoint uses the same tap in proxy mode, for the same reason.
- **The verdict is not the turn's.** The verifier is a separate process with its own exit
  code and its own JSON report; `cells[].verifierVerdict` is copied from that report.
- **A budget stop is a state, not a crash.** `cells[].budgetStop` is true when the driver
  classified the ending as `budget-exhausted`; the cell can still pass, because a
  budget-control sample is *supposed* to stop there. What it may never do is come out green
  as a `normal` ending.

`expect` is what keeps "it did what was planned" checkable. `real-smoke-fail` declares
`{"verifier": "pass"}`: the sample is for a correct answer, so the wrong answer it is
scripted to produce must make the cell **fail** and the command exit `1`. Declaring
`{"verifier": "fail"}` instead would prove only that a red lamp is red.

### Profiles

A profile is one JSON file under `eval/profiles/`, and it is the only thing that decides
which provider a run talks to:

```json
{"profileId": "local-scripted", "provider": "openai", "model": "pet-eval-scripted-model",
 "endpointMode": "scripted", "credentialEnv": "PET_EVAL_LOCAL_KEY",
 "contextWindow": 131072, "maxOutputTokens": 8192,
 "capabilities": {"imageInput": false, "toolCalling": true}}
```

- `provider` is passed to `pet-harness --provider` **verbatim**. `eval/profile.py` has no
  favourite and rewrites nothing: if the build has no such adapter, the binary refuses and
  that refusal is on the record instead of a silent substitution. Adding an adapter to the
  build is a new profile file, not an eval change.
- `credentialEnv` is a **name**. A profile that carries `apiKey` / `token` / `secret` /
  `authorization` at any depth is refused (`profile-invalid`), because a key in a file is a
  key in git and a bundle is kept forever. The value only ever travels in the child's
  environment; `Profile.record()` cannot contain it.
- `contextWindow` and `maxOutputTokens` are stated together or not at all, and they are
  handed to the harness through `--model-config`, so the window a run used is the one the
  profile declared rather than a number typed into a driver.
- `endpointMode: "scripted"` means the runner serves the sample's `scriptedTurns` from
  loopback: real HTTP, real SSE, no model. `"proxy"` means the tap forwards each request to
  `baseUrl` and the result is a real provider call.

`result.json` carries a `runRecord` with the profile (`secretPresent`, never a secret) and
the budget the run was actually held to, so "which configuration produced this verdict" is
answerable from the bundle alone.

## Suites and what they currently report

| suite | level | cells/cases | result |
|---|---|---|---|
| `gate-h0b` | E1 | 67 cells | **67 pass, exit 0** |
| `gate-fx1-cells` | E1 | 47 cells | **47 pass, exit 0** (identical to `evidence/45/h0c/fx1/scoreboard.json`) |
| `gate-fx1-selftest` | E1 | 46 cases | **4/4 steps, exit 0** |
| `gate-fx2` | E1 | 9 specs / 50 cases | **3/3 steps, exit 0** (12 green accepted, 38 red rejected) |
| `gate-fx3` | E1 | 12 green + 11 red + 2 gates | **pass, exit 0** |
| `gate-fx4` | E1 | 15 red + 13 green + 44 judge checks | verifiers pass, judge pass, **`dry-run` red** on two pre-existing drifts (see below) |
| `real-smoke-pass` | E3 | 1 cell | **pass, exit 0** — 2 requests, `completed`, verifier pass |
| `real-smoke-budget` | E3 | 1 cell | **pass, exit 0** — 1-request ceiling, `budget_exhausted`, 2 model calls, verifier fail (recorded, not asserted) |
| `real-smoke-fail` | E3 | 1 cell | **fail, exit 1** — wrong bytes, verifier `fail`: the failure is recorded as a failure |
| `real-autonomy-report` | E3 | 1 cell | scripted: **pass, exit 0** — 2 requests, `completed`, verifier pass. Real models: see `D:/dsh-pet-4.5/evidence/45/REAL-MODEL-AUTONOMY-2026-11-21.md` |
| `real-autonomy-edit` | E3 | 1 cell | scripted: **pass, exit 0** — 2 requests, `completed`, verifier pass. Real models: see the same report |

`eval validate` on `release45.json`: **162 specs, 12 excluded paths, 1 blocked**, plus
whatever `staleCount` says when you run it — and that number is the honest one to read.
When this file was last edited it was **107**, because the binary at
`target/debug/pet-harness.exe` had been rebuilt twice by a concurrent lane in one evening
(`5a0bc085c4b2…` is the approved pin; `317fb3095ac2…` was on disk at 01:44 and
`3666a09db98b…` at 01:49). See
`PIN-HISTORY.json::observations`: a pin re-moved under a running build describes a tree that
will not exist by the time anyone reads it, so it was recorded and not re-pinned.

Which of those rows are current, and which are the D0 record:

- **Current (re-run while writing this):** `gate-fx2` (3/3 steps, exit 0) and
  `gate-fx1-cells` (47/47, identical to the archive). Both are re-run evidence, not quotes.
- **The D0 record, not re-run today:** `gate-h0b`, `gate-fx1-selftest`, `gate-fx3`,
  `gate-fx4`. The first, third and fourth pin the harness **binary**, and those pins are
  stale right now (see the `staleCount` paragraph above), so running them would report
  `stale` rather than re-confirm anything. `gate-fx1-selftest`'s 12 spec pins are clean but
  its four steps take ~2.5 minutes and were not part of this lane.

Two reds that are not this batch's to fix, and are reproduced identically in
`evidence/45/h0c/fx4` (`run_fx.py --dry-run`, run there and compared):

- `schema-pins`: `schema/harness-summary-keys.json` predates another lane adding
  `tokensReserved`, `usageReservedRequests`, `verificationStatus` to the summary. Re-pinning
  it would stamp someone else's in-flight change as verified.
- `specs`: `specs/T12/T12-03-cross-restart-checklist.json` differs from what
  `make_specs.py` would emit (the W9 window calibration was applied by hand).

## Rebuilding this tree

```bash
python eval/tools/make_eval_tree.py            # copy -> adapt -> converge -> re-pin -> sync
python eval/tools/make_eval_tree.py --check     # report the copy plan, write nothing
```

The five steps are ordered and each is separately auditable. Re-pinning
(`tools/repin.py`) only moves a pin when the move is **provable**:

- `path-prefix-only` — the migrated file equals its archive original once the `eval/`
  prefixes are mapped back, and the archive original hashes to the old pin.
- `delegation-equivalent` — the file is one of the four that now delegate to `eval/core.py`.
- `binary-rebuild` — the harness binary was rebuilt (`--allow-binary`, recorded). This is a
  decision, not a proof: debug builds are not byte-reproducible, so the old binary cannot be
  compared. Old → new sha is in `eval/PIN-HISTORY.json` (`a013070768bf…`, `b3cd3f345e9f…`,
  `60fe4e394c0c…` → `5a0bc085c4b2…`), signed off there as `approvedBy: main-controller` /
  `approvedAt: 2026-11-16`. What makes it honest is the acceptance that follows: the re-run's
  verdict matrix is compared cell by cell against the historical scoreboard. The approval
  names **one build**; a later rebuild invalidates it, and `PIN-HISTORY.json::approval`
  says so. To undo the batch:

  ```bash
  python eval/tools/unpin.py --kind binary-rebuild            # report: 1 move, 60 specs, 108 pin sites
  python eval/tools/unpin.py --kind binary-rebuild --write    # put `old` back
  ```

  It matches by digest (both spellings), never by the record's role label. It counts a
  spec's sites where they physically sit — one walk per spec per move, with the ledger's own
  coverage cross-checked as `siteDrift` — it never rewrites a spec's own `pinHistory`, and it
  marks the reverted move **once**: a second `--write` writes no byte. After a rollback
  `validate` goes **red** for those pins — that is the correct outcome: a rollback says
  "unverified again", it does not hand back a green.

Anything that fits none of those stays stale and is listed. `eval/PIN-HISTORY.json` holds one
row per moved **asset** — `{at, kind, source, old, new, detail, specCount, siteCount, specs}`
— where `specs` is the coverage the move landed in: which spec, which eval cell, which digest
version, and which JSON field. A row per *pin site* was the old shape, and it cost twice: one
rebuilt binary landing in 108 pins became 108 rows a reader could not tell from 108 moved
assets, and `unpin` re-counted them as 230 sites over a corpus holding 108. `repin --write`
folds whatever it finds (the shape has one implementation, `eval/tools/pin_ledger.py`) and
merges the rows of one move instead of emptying the file, so a re-run neither double-counts
nor erases the record. It is still a run-scoped ledger rather than a history: the moves older
than the latest re-pin live in each spec's `pinHistory` and in the lane's input below.

### Re-pinning writes twice, then proves it

A move lands in the spec that promises it **and** in `eval/lanes/fx4/pin-history.json` --
the lane's *input*, which `fx_specs.spec_for` copies into all thirteen FX4 specs. That
second write used to be a person's job, and it was forgotten after three re-pins
(2026-11-17 15:40 and 18:41, 2026-11-18 04:27), each time making `make_specs.py --check`
report thirteen correct specs as "differs from the builder".

The input is now the projection of the specs' `pinHistory` and nothing else
(`tools/lane_pin_history.py`): `tools/repin.py --write` appends the moves it has just
written and then runs `make_specs.py --check` itself, failing the run when that is not
green. Moves are appended, never rewritten, so a re-pin cannot launder a hand edit; when
the record and the input disagree anywhere but at the end, `tools/repin.py --resync-lane`
is the explicit way to adopt the record. Nothing about this needs remembering:
`eval/tests/test_fx4_pin_history_sync.py` fails if the input is ever not the projection,
and includes the case where it lags by one move.

## Disposition of the evidence-era entry points

The scripts in `evidence/45/h0b`, `h0c/common` and `h0c/fx1..fx4` are **history, not
entry points**. They still run and they still describe what was done in November, but a
number now points at the H0-era harness binary and at pins nothing re-checks. For anything
that matters, use `cargo run -p xtask -- eval …`; the copies under `eval/lanes/` are the
ones that get maintained.

`evidence/45/h0c/README.md` remains the authoritative description of each lane's intent —
including §5, "known uncovered". This file does not replace it; it names the command that
supersedes the scripts.

## Not covered (do not read these as passing)

- A **real provider** endpoint, for any sample. `eval run` now exists and has been executed
  end to end, but every run so far used `local-scripted`, whose answers are a script, so
  `realProviderCalls` is 0 in every bundle. The branch that reaches a vendor is the same
  code path with `endpointMode: "proxy"`; what is unproven is the endpoint, not the plumbing.
- `eval run --surface headless|gui|package`: the value is recorded with the run and drives
  nothing. The branch this build executes is `cli`.
- A **real search engine** (`fx3/specs/T08/T08-S4-search-discovery.json`). The sample itself
  is no longer blocked: it declares a scripted SearXNG on loopback, which needs no key, and
  grades the tool table, the HTTP dial, the 429 classification and the discovery-then-fetch
  order (`lib/search_backend.py`, `verify/verify_t08.py`'s `search-*` batteries). What that
  does not prove is a real engine's answer or a real model's decision to search; the first is
  reachable with `run_sample.py --search-endpoint <url>` (same run, same verifier), the
  second belongs to the real-provider lane.
- Panel / `serve` / package surfaces (H0-E).
- `T12` "two compactions and three steps": reachability argued, never executed.
- The 12 excluded paths `validate` prints are `__pycache__` directories under a legacy
  `d1-coding` fixture; nothing else is excluded, and `core.exclusions()` reports the count
  so "a fixture was edited under an excluded directory" is a visible risk.

## `eval.context_fixtures`: executing `contracts/fixtures/context/*.json`

Those fixtures carry machine-readable assertions (`records`, `cases`, `invalidRecords`,
`invalidCases`, `digestVectors`, `counterexamples`, `scenarios`) next to the prose `rules`
they demonstrate. Until this executor existed, nothing in the tree read them; the rules
were kept alive only by hand-written unit tests. `eval/context_fixtures.py` reads every
fixture in a directory and recomputes each assertion it can decide from the fixture content
alone.

```bash
python -m eval.context_fixtures --fixtures contracts/fixtures/context   # text report
python -m eval.context_fixtures --fixtures contracts/fixtures/context --json
```

Exit codes: `0` every decided assertion holds, `1` at least one decided assertion does not
hold, `2` a fixture is unreadable, an unknown field showed up, or an assertion cannot be
decided. Undecidable items are listed with their missing input and they force `2`; nothing
unrecognised is counted as passing.

What is decided, and how the recipe was established:

- **Digest vectors** — `text_bytes_digest`, `system_prompt_digest`, `tail_digest`,
  `prefix_digest`, `tool_definition_digest`. The canonical form (`sort_keys`, no separator
  padding, real UTF-8) is not declared inside the fixtures, so it is not taken on faith:
  each recipe reproduces its vector's own `expectedDigest`, with two independent recipes
  (prefix + tool definition) agreeing on the JSON form.
- **Prefix assertions** (rules S1/S2/S3/S4/S5/S6, plus E1/E4/E5) — the recorded
  `isPrefix` / `comparedMessages` / `firstDivergentIndex`, `stableFieldsEqual` and
  `toolSchemaOrderEqual` are recomputed from the referenced projections' message digests,
  prefix bytes and tool order; the verdict/violations/cacheLoss bookkeeping is checked
  against the crossing rules. `cases` are required to be truthful, `invalidCases` are
  required to be caught by the rule they cite.
- **Ledger arithmetic** (rules L2/L3/L4/L5/L6/L7/L9) — per-row totals, cached/reasoning
  bounds, attempt key uniqueness, rollup-to-row sums, splittability and the missing vs
  superseded attempt split, plus `reconciliation.expected` against a recompute over the rows.
- **Token estimates** (T1/T1b/T2) and **compaction scenarios** (K1/K2/K3).

Not decided, and reported by name instead: the `epoch_digest` recipe (the vector gives only
`identity`, while rule E2 hashes `{identity, stableBytes}` and `stableBytesDigest` is an
all-zero placeholder), `message_digest` (the events behind `contentRef` are outside the
fixture), `tool_schema_digest` (no recipe declared and none of the plausible forms
reproduces the digest), K4 (the summary carries a claim count, not evidence ranges), every
`invalidRecords` entry with `rejectLevel: "schema"` (the cited `context.schema.json` /
`events.schema.json` is not in the fixture), and every rule id without a checker here
(B03-*, P2/P3/P5, E2/E3/E6, T3/T4, L1/L8).

The prose `rules` dict is read for its ids and reported as prose; it is not executed.

One fixture currently contradicts itself: `epoch-boundaries.json`
`cases[legal-append-same-epoch]` records `messagePrefix.comparedMessages = 1` for the
`projection:epoch-a → projection:epoch-b` pair, while `cases[assemble-revision-is-not-an-epoch-input]`
records `4` for the same pair — the pair has four messages and four identical digests, and
every other assertion in the corpus uses the previous projection's message count. The
executor reports it as `S6`.
