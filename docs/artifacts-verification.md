# Artifacts verification (`verifySpec {mode: "artifacts"}`)

Status: implemented in the Rust harness (default verifiable artifact). This file describes
the *semantics* of the mode and what a pass may be read as; it does not claim any document
was checked for its content.

## Why the mode exists

A turn can only end `completed` when a `verificationId` names a `verified` record
(`contracts/turn-lifecycle.md`, rule L8). Until this mode, the only way to produce one was
to give the submission a `command` — and the submission is written by the model's side of
the product. A model that names the program that judges it can name one that exits 0, so
"verification" degenerates into the model agreeing with itself.

Artifacts mode removes that lever. The submission states *that* the turn's artifacts should
be checked and states nothing about how. The expectation comes from the harness's own record
of what the turn wrote, and the judge is a separate process that recomputes every digest
from its own read.

## Submission

```json
{"text": "…", "verification": {"mode": "artifacts"}}
```

`mode` is optional; its other value is `"command"`, which is the pre-existing shape and
behaves exactly as it always did (`command`, `cwd`, `expectExitCode`, `expectFile`,
`expectDigest`). With `mode: "artifacts"`, each of `command`, `cwd`, `expectExitCode`,
`expectFile` and `expectDigest` is **refused** rather than ignored: the submission asked for
a criterion this mode does not take, and silently dropping the field is how a caller ends up
believing something was checked that was not. An unknown `mode` value is refused by name.
Both refusals happen before the turn starts, so no model call and no token is spent on a
submission that could never complete.

## When the submission has no verification

A turn that actually wrote workspace deliverables and has no submission `verification` does not invent a passing criterion. It closes `delivered_unverified` unless it already ran at least one `exec.run` command to a real zero exit. Only then does the harness offer one bounded, tools-withheld request to select a verification command from those exact prior executions (bounded to 32 distinct candidates).

The reply must match a stored argv, working directory and zero expected exit exactly; a new command, a different directory, a non-zero expected exit or an added `expectFile`/`expectDigest` is not accepted. No candidate or no match means no verification child and no evidence record. If the supplement request itself fails (a provider/transport failure such as `http_error_no_body`, a timeout, or a request that cannot be sent), its reason detail and pending items name the supplement failure with the provider's error detail and state that prior successful `exec.run` candidates already existed; it is not reported as a model refusal or as the absence of candidates. With no delivery blocker the turn still closes `delivered_unverified` with `delivered_without_criteria`; when a spent ceiling (wall clock or request limit) sends it through the existing delivery-blocker terminal instead, that terminal and its budget reason keep their existing `failed · verification_inconclusive` semantics while the same supplement failure and candidate facts travel in its reason detail and pending items. A shared parent-budget refusal and cancellation keep their existing budget/cancel terminals. A prior `exec.run` is only a candidate, never a reusable approval: every independent verification run asks the host `ApprovalBroker` again. Denial, expiry, cancellation or a refusing broker prevents the spawn; an unattended host can approve through its explicitly configured broker, but is never allowed merely for being unattended.

An approved command is run by the ordinary independent `ProcessVerifier`, with the existing bounded follow-up path and real exit/stdout/stderr evidence. Its records and terminal details say that the model selected a prior command in the one-time supplement. That is an independent execution signal about that command's exit status, not an aesthetic or overall-quality judgement. A first-verification refusal returns to clean `delivered_unverified`; once an earlier verdict exists, a later refusal never erases it or writes replacement evidence. Submission-declared verification does not use this supplement path.

## What the harness records

While the turn runs, the loop records every **successful write** — a tool whose declared
effect class is `write`, that reported `succeeded`, and whose prepared target is a file:

- the path the tool's own `prepare` observed (already normalized, inside the workspace),
  never a path taken from the model's text;
- the digest read back by the loop **after** the write completed, from its own read of the
  file — not the digest the tool reported, because the expectation must not be a copy of
  what the writer claimed.

The record is **turn-scoped**. There is no process-wide ledger: a later turn that wrote
nothing must not be able to verify against files an earlier turn left. Writing the same path
twice keeps the last write — the check is about the state the turn left behind. A write whose
result could not be read back is recorded as such and cannot pass.

Tools that read, list or delete leave no artifact.

## A program's output

`exec.run` has no path it could observe in `prepare`: the command decides what it writes.
Its attribution therefore comes from a comparison instead of a target — the tool scans the
workspace before it starts the child and again after it has reaped it, and returns the
difference in its structured `details` (block `workspaceChanges`, schema
`pet-workspace-changes-v1`):

- `added` and `modified` name every file whose bytes differ, each with the digest the scan
  computed (`modified` also carries the digest it had before);
- `removed` names files that are gone, and is reported only for completeness — a file that
  no longer exists is not something a check can stand on;
- `refused` names what the scan declined to read and why (`workspace_link_not_followed`,
  `workspace_path_outside_root`, `workspace_file_too_large`, `workspace_scan_limit_reached`,
  `workspace_scan_cancelled`, `workspace_entry_unreadable`), so "not in the list" is never silently the same as "not
  looked at";
- `complete` is `true` only when both scans read the whole tree.

The loop reads that block back and adopts `added` + `modified` into the turn's ledger. It
does not take the block on faith:

- a path that does not resolve **inside this turn's workspace** is dropped, so a tool (or a
  bug in one) cannot widen what a verification stands on by claiming a path outside the
  fence;
- the recorded digest is the loop's **own read** of the file after the execution, not the
  digest in the block — the same rule as a write, and the same reason;
- a file that will not read back is kept with no digest, which fails the check rather than
  passing it.

The exit code is not a filter. An experiment that fails can still leave the report or the
figure the check is about, and artifacts mode judges landing and structure, not success.

What the comparison can claim is bounded by what it measures: it is a *window* around the
child, not a causal trace. A file another writer touched inside that window is attributed to
the execution as well, and a file the child wrote and deleted again leaves nothing to
attribute. Neither makes an entry untrue — every adopted path is read back by the loop and
checked by the checker — but "this run produced that file" is not a statement the scan makes.

### What the scan will and will not read

Two scans run around every `exec.run`, so both are bounded: at most 4 096 files, 16 MiB per
file and 256 MiB in total, with a five-second deadline (the ceilings are
`pet_kernel::artifacts` constants; the deadline belongs to the scanner). Dependency and
cache directories (`.git`, `.hg`, `.svn`, `node_modules`, `.browsers`,
`.dsh-delivery-evidence`, `__pycache__`, `venv`, `.venv`, `.mypy_cache`, `.pytest_cache`,
`.tox`, `.gradle`, `target`) are never entered; build *output* directories (`build`,
`dist`, `out`) are deliberately not on that list, because a deliverable often lands there.
`.browsers` is Playwright's default in-workspace browser install, so installing a browser
is not read as an artifact of the run that installed it. Links are never followed — every
entry is resolved, and one that lands outside the workspace is refused rather than
attributed.

A scan that hit a ceiling says so twice: `complete: false` in the block, and a line in the
tool's own summary. An incomplete scan can still contribute the files it did see; what it
cannot do is claim that nothing else changed.

## What the checker does

`pet-harness verify-artifacts --manifest <file>` — a subcommand of the same binary the
verifier is spawned from — reads the manifest and checks each entry:

| kind (by extension) | checks |
|---|---|
| `.docx` | the file is readable, opens as a zip, `word/document.xml` parses, and the body text is non-empty. The parser is the one `doc.read` uses. Every picture the body embeds must resolve (through `word/_rels/document.xml.rels`) to a media part that is in the same zip and is not empty; a `r:embed` naming no relationship, or a relationship pointing at a part the package does not hold, is a failure. A relationship with `TargetMode="External"` is a link and is counted, not demanded. The image bytes are never decoded or judged. |
| text (`.txt`, `.md`, `.json`, `.csv`, source, …) | the bytes decode as UTF-8 and hold non-whitespace content. |
| anything else | the digest only. No format check and no quality claim. |

Every kind is also checked for existence and for an unchanged digest. An artifact that is
missing, changed, unreadable, has no recorded expectation, is empty, is not text when it
should be, does not parse, or is a Word package whose pictures do not resolve is a
**failure** with a reason code (`artifact_missing`, `artifact_digest_changed`,
`artifact_unreadable`, `artifact_digest_unknown`, `artifact_not_text`,
`artifact_empty_text`, `artifact_unparsable`, `artifact_empty_body`,
`artifact_image_reference_broken`) and a one-line detail naming the path and both digests
where both exist.

A pass on a `.docx` therefore says something specific about a figure: the document is a
package, it holds text, and each picture it embeds is reachable from the file itself. It
says nothing about what the picture shows, and nothing about whether the document *should*
contain it.

An empty manifest is never a pass (`no_artifacts_written`): a turn that produced nothing has
nothing to show. A report that does not describe the manifest that was sent is not evidence
and cannot pass either.

## What a pass means — and does not

A pass means exactly:

> 仅产物落盘与结构核对，未执行功能/内容检查（artifacts landed and structurally checked only;
> no functional or content check was run）

That sentence is `pet_kernel::artifacts::ARTIFACT_SCOPE_NOTE`. It is written by the checker
itself and quoted unchanged by the verification record's `notes` and by the turn terminal's
reason detail, so every consumer quotes one source.

- The completion reason code stays `completed_verified`, with that sentence as its `detail`.
  A UI that renders the code alone would show an artifacts pass as indistinguishable from a
  command check; rendering the detail is what keeps the difference visible.
- The verification record's `claim.claimKind` is `artifact_built`, not `task_completion`:
  the narrower claim is the true one.
- `verifier.independence` is `separate_process`, and the record names the checker version
  that produced it.

## Failure and continuation

A failed verdict is made durable exactly like a command check's: the finding goes back to the
model as a follow-up intent in the same turn (at most three), the checker runs again after
every answer, and only a run that passes completes the turn. A turn that cannot go on —
cancelled, at a ceiling, an unknown side effect, a refused approval — keeps its own terminal
and issues no follow-up.

**A checker that judged nothing is not a failed verdict (D4.5-A8).** When the checker was
stopped at its deadline, printed more than the capture accepts, or produced no report this
build can read, the run says nothing about the artifacts. Those cases are `Inconclusive`, and
the turn ends `failed·verification_inconclusive` with a partial delivery and `pendingItems`
naming the missing judgement — not `verification_failed`, which now means the checker did
judge and said no. No follow-up is issued either way in that case: there is no finding for the
model to act on, only a broken instrument.

## Operational properties

- **Never opens the store.** `verify-artifacts` parses a manifest, reads files and prints a
  report: no `Store::open`, no `HarnessConfig`, no recovery. The harness that spawned it holds
  the single-writer lease for the whole turn, so a checker that opened the store would turn
  every artifacts verification into a lease failure — or become a second writer on a live
  store. A test holds the lease and asserts the store directory is byte-untouched.
- **Same scrubbed environment as any verification child**: credential-shaped variables
  (the product's key, provider keys, `*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`,
  `*_CREDENTIAL(S)`) are not inherited; `PATH` and everything else is.
- **Bounded**: the child runs under the verifier's deadline (`PET_VERIFIER_TIMEOUT_MS`,
  default 120 s) and its output under the same capture ceilings as a command check. A run
  past either is never a pass.
- **Manifest lifetime**: the manifest is a per-attempt file in the system temp directory,
  removed when the child exits. Nothing is lost: every expected and observed digest is in
  the per-artifact evidence items.
