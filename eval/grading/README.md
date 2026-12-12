# `eval/grading/` — the external verifier's contract

`eval/paired.py` starts a system, holds it to a ceiling, and then asks **one other process**
whether the arm answered the task. That process is the verifier, and this directory is where
it lives: `manifest.json` names it, `README.md` (this file) is its contract, and
`verifiers/` holds the example implementation that both arms are graded by.

The rule the directory exists for: **the grader is never the runner.** A verdict this
directory produces is read from a file the grader wrote; nothing in `paired.py` re-derives
it, and no grading logic is imported into the runner. A runner that also judged would be a
runner grading its own experiment.

## What the runner hands a verifier

Three facts, one process, started **after** the system under test has exited:

| argv | meaning |
|---|---|
| `--artifact <dir>` | that arm's own artefact directory. Owning it is the arm's job; reading it is the grader's |
| `--criteria <file>` | the chain's criteria document, written once per chain and handed to both arms unchanged: `{"chainId", "task", "criteria": [<line>, …]}` |
| `--out <file>` | where the verdict is written. The runner deletes a stale file first, so "no file" means the grader wrote nothing |

The argv is the `args` template of the chosen entry in `manifest.json`, expanded with the
placeholders `paired.PLACEHOLDERS` documents (`{artifact}`, `{criteria}`, `{verdict}`, …).
Environment: a home of its own, inherited variables that point into the other arm removed,
and the list of what was removed recorded in the result (`strippedEnv`).

## What a verifier must write

One JSON object, at `--out`:

```json
{"status": "pass", "failedCriteria": [], "reason": "答案里逐条对上了三条判据"}
{"status": "fail", "failedCriteria": ["退出码是 0"], "reason": "构建失败，退出码 1"}
```

- `status` — one of `eval/verify.py`'s `STATUSES` (`pass`, `fail`, `stale`, `skipped`,
  `infra`, `unexecuted`). Its common aliases (`ok`, `passed`, `failed`, …) are normalised;
  **an unknown status is never a pass** — it becomes `fail`.
- `failedCriteria` — the criterion lines that did not hold. Required in practice when the
  status is not `pass`: a bare "fail" leaves nobody anything to fix.
- `reason` — one sentence a human can read. Written into the result verbatim.

Exit code is about the **verifier**, not the answer: `0` means "I judged it" (whatever the
verdict), non-zero means the verifier itself failed. Its status is still read from the file —
a grader that exits 1 but wrote `pass` is believed on the file and the exit code is kept in
the log for the reader.

## What the runner refuses, and why each refusal is readable

| shape | recorded as | the sentence the result carries |
|---|---|---|
| no verdict file | `infra` | `the verifier wrote no verdict.json` |
| the file is not JSON | `infra` | `the verdict is not JSON: <parser message>` |
| JSON but not an object | `infra` | `the verdict is not a JSON object` |
| status unknown to `verify.STATUSES` and its aliases | `fail` | never a pass: an unreadable verdict is not a good one |
| the process did not finish inside `timeoutSeconds` (default 300) | `infra` | `the verifier did not finish inside its wall clock` |
| the process could not be started | `infra` | the OS error |

All six are `infra`, never `pass`: "the grader broke" is not evidence about the system.

## Isolation rules a verifier must obey

- **Read one arm, judge one arm.** The other arm's roots are not in the argv, and the run's
  result records `verifierForbiddenPaths` — any argv entry under the sibling's roots.
- **Never read the sibling's home.** A canary file with a random nonce is planted there
  before each verdict; if the nonce appears in the verdict text the run is thrown out as
  `infra` (`canary.inVerdict`). This is the one isolation claim that is measured rather than
  promised.
- **Do not write into `--artifact`.** The artefact is the arm's evidence, and a grader that
  edits its evidence has graded something else.
- **No model call to judge the thing that just used a model**, when the task is mechanical.
  The example here is deterministic on purpose (see below). A rubric judge is a different
  kind of grader and the design forbids the same model in the same context judging its own
  output.

## The example verifier: `verifiers/criteria_lines.py`

Deterministic, offline, no model: every line of `criteria` must appear in
`<artifact>/answer.txt` (case-insensitive, whitespace-normalised). It exists to prove the
contract end to end — a real chain replaces it with a grader that checks files, exit codes
or a rubric, and keeps the same three argv facts and the same verdict shape.

```bash
python -m eval.paired grading --grading eval/grading        # is the contract itself sound?
python -m eval.paired run --manifest <suite> --out runs/x   # the suite names this grader
```

## Design note (§16.5 divergence, stated rather than silently resolved)

`docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.5 spells the verdict as five fields —
`task_success, handling_correct, infrastructure_valid, first_failure, evidenceRefs`. The
runner reads three (`status`, `failedCriteria`, `reason`) and `verify.normalize_status`
owns their vocabulary. Writing the other two would be payload nothing consumes, so this
directory declares the three-field contract only. If a chain needs the richer shape, it
belongs in the verdict **as extra keys** (the reader ignores them) with a consumer added at
the same time — not pre-written here.

`grading.isolation.canaryPath` from §16.5 is likewise not used: the runner plants its own
canary with a per-run nonce at `<arm>/home/paired-canary.txt` (`paired.CANARY_FILE`), which
is stronger than a checked-in file — a static canary path can be learned, a per-run nonce
cannot.
