# Independent review (P1-16)

Status: implemented in the Rust harness as `pet_harness::review` (ledger P1-16; book
§5.1.3 and §10.4.3.2). This file describes what a review *is*, what a `pass` may be read
as, and — the important part — who is allowed to decide.

## Why it exists

`reviewer` used to be a role **label**. `FISH_ROLE_KINDS` accepted the string, a batch could
dispatch a subtask under it, and that was the whole of it: no process read what the turn
left, so "self review" was the same model, in the same conversation, with the same tools and
the same context that produced the work, thinking again. A model that never opened the diff
can only review its own intention.

A review is now a real step:

1. it reads the **real material** from the workspace, not the model's account of it;
2. it asks a **model call that is isolated** — no tools, no conversation, one message;
3. it requires a **structured answer**, and an answer it cannot read is `unclear`, never
   `pass`;
4. it files the conclusion as **content-addressed evidence** with a `reviewRef`, not as a
   sentence in a chat log.

## What is reviewed

```rust
ReviewSubject {
    identity,      // the finished turn (turn_id is required); session/branch scope the records
    workspace_root,
    goal_id,       // Some(..) when the turn is one attempt of a goal settlement
}
```

A review is about **one turn** and the state its workspace is in now. There is no "review of
the project": material that cannot be attributed to the turn described would make the
findings unattributable too.

### Material

Two sources, chosen by the workspace, stated in the record as `material.source`:

**`git_diff`** — the workspace is inside a git work tree. The material is

- `git diff` over the workspace (`--no-color --no-ext-diff --no-pager`, scoped with `-- .`
  so a workspace that is a subdirectory of a larger repository is reviewed for its own paths
  only), and
- the **untracked** files `git status --porcelain=v1 -uall` names, each read whole.

The second half is not a convenience. `git diff` shows nothing for a file the turn *created*,
and a review that only saw modifications would pass a turn whose entire deliverable is new.

**`turn_files`** — the workspace is not a git work tree (or `git` cannot be started). The
material is the files **this turn's own durable records** name as written, each read whole:

- a `tool_call` whose `effectClass` is `write` and whose prepared target is a file
  (`target.targetKind = file`, `target.normalizedTarget`), and
- the `added` / `modified` paths an `exec.run` scan attributed to this turn
  (`tool_result.artifacts`).

The list comes from the log, never from the model's prose and never from file timestamps: a
file another writer touched inside the turn would otherwise be reviewed as this turn's work.

**`nothing`** — neither path found anything. That is `unclear` (`parse.state =
not_attempted`, no model call, no request spent), for the same reason artifacts verification
treats an empty manifest as not-a-pass: "I saw no change" and "there was no change to see"
are the same sentence, and only one of them is a review.

Bounds, stated rather than silent:

| bound | value | when hit |
|---|---|---|
| `REVIEW_MATERIAL_MAX_BYTES` | 128 KiB | the material is cut at a character boundary, `material.truncated = true`, and the note says the reviewer did not see all of it |
| `REVIEW_FILE_MAX_BYTES` | 48 KiB | that file is named in the material and not read, `truncated = true` |
| `REVIEW_EVENT_SCAN_LIMIT` | 5 000 events | the scan may not reach the start of the turn; the note says so |
| `REVIEW_GIT_TIMEOUT_MS` | 10 s | the `git` child is killed and the review fails with `ReviewError::Material` — no material, no verdict |

`git` runs with the credential-shaped variables removed (`pet_kernel::exec_env`), a null
stdin, a nulled stderr, and its stdout drained on its own thread: a diff larger than the pipe
buffer must not deadlock a process waiting for the child to exit.

## The request

One `ProviderRequest`:

- **`tools: []`** — the reviewer holds no tool, so it cannot run, read or write anything;
- **one user message** — a review requirement, the closed JSON shape, and the material;
- **no conversation** — none of the history that produced the work, at any position;
- `attempts_remaining: 1` and `deadline_ms` (`REVIEW_DEADLINE_MS`, 120 s): one review that
  did not finish is not evidence and is not retried;
- `max_tokens` = `min(REVIEW_MAX_TOKENS, the model's declared max_output_tokens)`.

Same provider as the turn is allowed and normal. Independence here does not mean a second
endpoint; it means the answer was produced without the tools and without the context that
made the work, so the model cannot be helped along by its own story of what it did.

A failed or cancelled request returns `ReviewError::Provider` and writes **nothing**. An
`unclear` record would say "asked, could not judge"; the truth would be "never asked".

## The answer

```json
{"verdict":"pass|fail|unclear",
 "findings":[{"path":"<a path the material names>",
              "line":<optional 1-based line>,
              "severity":"error|warning|info",
              "message":"<one sentence>"}]}
```

The `{...}` span is extracted (a model may wrap it in a fence or a sentence); everything
inside is then held to the schema. All or nothing, on purpose:

- no JSON object → `unclear`, `parse.state = unparsable`, reason `no_json_object`;
- a field of the wrong type, or a missing `severity`/`message` → `unclear`, `unparsable`,
  reason `schema: …`;
- a `verdict` outside the three → `unclear`, `unparsable`, reason `unknown_verdict`;
- a `severity` outside the three → `unclear`, `unparsable`, reason `unknown_severity`;
- an empty `path` or `message` → `unclear`, `unparsable`, reason `incomplete_finding`.

Keeping the readable half of a half-read answer would file findings nobody stood behind while
telling the caller the reviewer's verdict survived. The raw text is in the record either way.

Two further rules that are not the model's to decide:

- **`pass` + an `error` finding is `unclear`** (`reason = contradictory_pass`). A reviewer
  that says "no defect" and then names a defect has contradicted itself, and reading that as
  a green light is exactly the rubber stamp this module replaces. The finding is kept.
- **A `pass` with nothing to review is impossible**: no material never reaches a model.

`path` is the reviewer's own text — an address a person reads. It is not resolved, not
checked against the material, and not used to decide anything: findings are advice, and a
finding about a file the material never showed is a reason to distrust the review, not a
fact about the workspace.

## The evidence

The whole record — verdict, findings, parse state and reason, material source/digest/bytes/
truncation/files, the reviewer's provider/model/`toolsOffered: 0`/`messageCount`/`maxTokens`,
and the raw answer — is serialized and written to the store as a blob:

```
reviewRef = blob:<sha256 of the record bytes>
```

The same spelling verification evidence uses, for the same reason: the conclusion is a
record with an address, and `read_review(store, ref)` reads it back, re-hashing the bytes and
refusing a reference whose digest is not the content, and refusing a blob that is not a
review record. `schemaVersion` is `pet-review-evidence-v1`.

The reference is also filed as a store **audit** row (`kind = "turn_review"`, with
`reviewRef`, `reviewDigest`, `verdict`, `parseState`, `turnId`, `goalId`, material digests),
so a process that restarted can find the review without having been handed the digest.

**Known gap, stated rather than hidden.** The RPC `blob.read` gate serves a digest only when
an *event* of the profile references it (`Store::blob_is_referenced`). No event category in
`contracts/events.schema.json` can carry a review record, and the branch lane's `kind` table
is closed, so a review blob is reachable through `Store::get_blob` (and therefore through
`read_review`) but not yet through `blob.read` over IPC. Making it reachable there is a
contract change — an event category for review evidence — and is deliberately not part of
this batch (the contract files are out of scope for P1-16). Until then a client reads a
review through `read_review`, exactly as it reads the audit row.

## Authority: whose verdict is it

**The reviewer has no write permission and no authority.**

- It calls no tool, and its request carries none.
- It changes no file: the module writes to the store and nowhere else.
- It advances nothing: it emits no event, writes no turn state, cannot settle or fail a turn,
  and cannot end a goal.
- Its verdict is **advice**. The judge is `verification`
  (`contracts/turn-lifecycle.md`, rule L8): a turn completes on a `verified` verdict from an
  independent verifier, and no path in this build turns a review `pass` into one.

That is why the record is filed under its own audit kind and **not** as
`verification_evidence`: a reader that found a review under that category would read it as
the judge's verdict, which it is not. A review may inform a person, a goal card, or a
verification criterion's author. It may not stand in for the criterion.

## What a `pass` means — and does not

A `pass` means exactly:

> one model call, given this material and no tools, reported no defect it could see

It does **not** mean the change is correct, that the tests pass, that the code runs, or that
the turn met its goal. The reviewer executed nothing; it read text. Its `pass` over a diff
whose defect is a runtime behaviour is a `pass` it was not equipped to withhold — which is
precisely why verification, not review, is the gate.

Conversely a `fail` is a finding to look at, not a verdict: it names a path and a sentence,
and a person or a follow-up turn decides.

## Operational properties

- **No turn state is touched.** No event is emitted; the only durable writes are one blob and
  one audit row. A review can therefore run beside a live turn without touching its lease
  bookkeeping, and a cancelled review leaves no record at all.
- **Blocking work off the runtime.** The material gathering (git child, file reads) runs on
  `spawn_blocking`; a review is a step inside an async turn and must not hold a worker.
- **Bounded twice**: the material by bytes, the child by a deadline.
- **Entry points**: `pet_harness::review::review_turn(provider, store, subject, cancel)` and
  `Harness::review_turn(identity, goal_id, cancel)` — the latter only hands the module the
  process's own provider and store, so a caller cannot accidentally review a different
  workspace than the one the harness is working in.
