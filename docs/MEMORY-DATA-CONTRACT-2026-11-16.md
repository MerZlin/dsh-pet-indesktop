# Memory contract (`memory.*`)

Memory is what the assistant is allowed to remember about **the user and their projects**.
It is a fact domain of its own, not part of the run history: it outlives every turn, it is
edited directly by the user, and it is **not** subject to the event retention window
(pruning last month's turns is not a reason to forget what the user said).

This document carries the rules that the JSON shape cannot: who chooses a scope, what a
refusal means, and which answers a client must never invent.

- Storage: `pet-store` (`memory_entries` / `memory_changes` / `memory_imports`), one
  writer thread, one transaction per mutation. There is no second SQLite writer.
- Service: `pet-harness::memory_service`. `pet-rpc` only transports it.
- Wire types: the rows themselves (`pet_store::memory::MemoryEntry`, camelCase).

## 1. Methods

| method | params | reply |
|---|---|---|
| `memory.query` | `{scope?, workspaceId?, personaId?, sessionId?, text?, limit?, includeArchived?}` | `{kind:"memoryQuery", entries[], truncated, scopes[]}` |
| `memory.read` | `{entryId}` | `{kind:"memoryRead", entry \| null}` |
| `memory.mutate` | `{mutationId, expectedRevision?, operation, entryId?, draft?}` | `{kind:"memoryMutation", outcome, entry?, reason?, detail?, currentRevision?, addedSource?}` |
| `memory.import` | `{batchId, sourceNamespace, sourceDigest, importVersion, entries[], diagnostics[]}` | `{kind:"memoryImport", outcome, imported, merged, skipped, receipt}` |
| `memory.observeFiles` | `{observations:[{workspaceId,path,digest,observedAt}]}` | `{kind:"memoryObserve", marked, entries[]}` |

`draft` = `{scope, scopeId, kind, text, origin, sourceRefs?, subjectKey?, predicateKey?,
pinned?, observedAt?, sourceDigest?, sourcePath?}`.

Operations: `add` / `revise` / `archive` / `restore` / `forget` / `purge`.

### The same names as model tools

Three of these names are also **tools the model calls**, and the tool is the narrower surface:

| tool | reads/writes | bounds |
|---|---|---|
| `memory.query` | read | one page, ≤ 50 rows (default 20), 16 KiB; `scope` / `query` (case-insensitive substring) / `cursor`; archived rows are never returned |
| `memory.read` | read | one row by id, 8 KiB |
| `memory.remember` | write (a proposal) | one line, ≤ 500 characters; `origin: extracted` by default, or `explicit_user` with a matching explicit request in the current user message |

The tool binds the identity itself (the store's profile, the process's workspace and
character, this turn's session) and the model cannot name another one; a `session` row is
read only by a query that asks for that scope. A tool answer also never replays a
credential-shaped text — a row like that is shown as withheld, because a legacy import never
passed through §3's gate. What is *not* a tool: `memory.mutate`, `import`, `observeFiles` and
the archived/restore verbs are client surfaces, so a model cannot archive or forget a row.

## 2. Scope is data, and the host chooses it

| scope | visible to | scopeId supplied by |
|---|---|---|
| `user` | every workspace, every persona, of one user profile | **the authority** (the store's own profile id; a client's value is replaced) |
| `workspace` | that workspace only | the host that owns the workspace registry |
| `persona` | that persona only | the host that owns the character slot |
| `session` | that session only | the session owner |

A query that names **no** workspace/persona/session sees **no** rows from those scopes. "I
did not say which project" is not "all projects", and the answer says which scopes it
looked at (`scopes[]`) so an empty result is explainable.

A `user`-scope draft whose `scopeId` names somebody else is not an error and not a second
profile: the authority binds it to the profile that is writing.

## 3. Two gates, and a refusal is a result

`memory.mutate` answers `outcome:"refused"` (a **result**, not a JSON-RPC error) with
`reason` ∈ `credential` / `authorization_claim` / `automatic_promotion` / `empty_text` /
`too_long` / `scope_not_owned` / `missing_draft`, plus a `detail` that names the pattern
**and never the value**.

- **Credential** — a key/cookie/token/PEM shape. It never becomes a row; a client that
  gets this must say so ("this looks like a password or key, I did not save it"), not
  retry and not rewrite it as "didn't save".
- **Authorization claim** — a sentence that says something is allowed / was approved / the
  budget is unlimited. Permission, approval, budget and tool availability are decided by
  the execution policy and are never shared through memory (§15.2 of the design). There is
  also no field in which such a grant could be stored: `kind` is a closed set of
  `preference|fact|lesson|topic`.
- **Automatic promotion** — an `extracted` / `observed_tool` line pointed at the shared
  `user` profile. Promotion needs the user's own act, so a persona line cannot become "a
  real thing that happened to the user". An `explicit_user` proposal is the exception: the
  current user message (the harness's recorded original user text, not model arguments)
  must use an explicit direct request form — a direct prefix（`记住…`、`请帮我记住…`、
  `我要你记住…`、`帮我记住…`）or a trailing request form（`…，帮我记住`）— with only a small
  closed set of lead-ins（如 `同时`/`另外`）. Request/blocking grammar — `禁止记住`、`我会记住`、
  `我已经记住`、`不要记住`、`请不要帮我记住` 等, questions, quotes/reporting and translation —
  is refused. Quoted spans (all single/double/Chinese quote forms; apostrophes such as
  `don't` are preserved) are tracked by their original byte positions. Sentence splitting
  happens only outside quotes (Chinese/English sentence punctuation and newlines), while
  structural checks use a mask that hides quoted characters; remembered content is always
  sliced from the original string, so quotes inside content（如 `我的编号是‘A-17’`）are
  preserved verbatim. A directive inside a quoted span never authorizes anything. Material
  context persists after a material-introducing sentence（如 `请翻译以下内容：`）across lines
  until an outside-quote task connector（`另外`/`同时`/`还有`/`然后` 等） begins a sentence
  that itself contains a valid direct remember request; connector-free material（如
  `然后继续工作。`、`同时，第二句。`）does not end material, while
  `请翻译：‘hello’。另外记住我的编号是 A-17。` and `另外，记住我的编号是 A-17。` accept the
  new task after stripping the connector and its surrounding comma/colon/whitespace. A
  retraction inside quotes is ignored. After a direct request is found, any outside-quote
  withdrawal/cancel/stop/forget/delete clause in the same comma-separated sentence or a later
  sentence（如 `请撤回`、`请取消`、`不需要记住`、`无需记住`、`不必再记住`、`请忘记`、
  `请把我的编号删掉`、`请把这条记忆忘掉`、`删除这条`、`删掉刚才那条`、`移除这条记忆`、
  `去掉这条`、`不记了`、`这条不要了`、`Don't store it`、`Don't record this`、
  `Delete this memory`、`把这条删了`、`删了这条记忆`）cancels the whole authorization.
  Deletion polarity is judged by negation immediately tied to the deletion verb:
  `请不要删除这条记忆` / `不要删掉它` is a negated deletion and is not a withdrawal, while
  negation inside the object（`请删除我不喜欢蓝色这条记忆`）or `别忘了删除这条记忆` /
  `Don't forget to delete this memory` does not negate the deletion. Explicit file/other
  objects such as `临时文件`/`file` without a memory object（记忆/fact/编号/内容）do not
  withdraw the remembered memory（`删除这个临时文件`、`Delete this file`）; referential
  targets（这条/刚才/它/此/该/其/this/that）still point to the current memory. Negated
  memory/save instructions cover Chinese `记/记住/记得/保存/记忆` and English
  `remember/store/record/save/keep`, while a plain negated fact sentence（如 `我不喜欢蓝色`）
  is not a retraction. Curly apostrophe U+2019 inside words such as `don’t` does not close a
  quote span; only a right quote at a non-word boundary closes it. That check applies to the request form, not to the remembered content itself:
  a direct request may remember a negated fact such as 「记住我不喜欢蓝色」, and the content
  keeps its original characters, including signs (`-17` is not `17`) and negation words.
  Memory text consistency is exact: only outer whitespace and explicit sentence-final
  punctuation are trimmed from both sides, then the remembered content and the proposal
  must be equal character for character.
  No pronoun substitution, case folding, stemming (`ABCS` ≠ `ABC`), substring/truncation
  (`A-17` ≠ `A`/`17`), clause reordering or negation rewriting is allowed; the tool
  description tells the model to copy the remembered content verbatim. Machine-authored
  turns — scheduler/goal continuations, integration and child-task instructions — cannot
  supply that authorization even when their generated text contains "记住".

## 4. Revisions, duplicates, contradictions

- Every applied mutation moves `revision` forward by exactly one and leaves one
  `memory_changes` row. `expectedRevision` is a compare-and-swap: a stale value answers
  `outcome:"conflict"` with `currentRevision` and the current entry, and **writes nothing**.
- Identical normalised text in the same (profile, scope, scopeId, kind) is **one row**:
  the reply is `outcome:"merged"`, `addedSource` says whether a new source ref arrived.
  Normalisation folds whitespace only — digits, units and negation are content.
- The same `subjectKey`/`predicateKey` with a **different** value keeps both rows `active`
  and gives them the same `conflictGroupId`. Nothing adjudicates between them; the reader
  shows both.
- The same `mutationId` with the same request answers `outcome:"replayed"` with the
  committed entry and does **not** move the revision. The same id with different content is
  a caller bug (`-32602`), not a save.

## 5. Forget, purge, review

- `forget` → `status:"archived"` + `retainUntil` (30 days). Recoverable with `restore`.
- `purge` → `status:"deleted"`, `text` cleared, tombstone keeps the id and the sources.
  This is the settings page's explicit "delete".
- `observeFiles` marks a workspace fact `review:"stale"` (待复核) when a later observation of
  its source file reports a different digest. The **text is not rewritten** and the row is
  not deleted: the file stays the live authority for a project fact, so the honest answer
  is "what I was told no longer matches what is there". `observedAt` keeps the original
  observation time so a reader can see how old the belief is.

## 6. Import (the three-step migration)

`memory.import` is idempotent by `batchId`: a re-run answers `outcome:"replayed"` from the
receipt and adds zero rows. Each imported row keeps `importKey`
(`sourceNamespace#legacyId#importVersion`), `origin:"legacy_import"`, the source namespace
as `sourceRefs[0].engine`, and its `pinned`/`archived`/hit count. A line the gates refuse is
counted in `skipped` and named in `receipt.diagnostics` — never silently dropped.

The migration itself lives on the product side (`pet/chat/memory_migration.py`): read-only
enumerate → import → write a receipt next to the config dir and stop reading the legacy
JSON. The legacy file is never modified, so rollback is "use it again".

## 7. What a backend without memory answers

`-32601 method_not_found` with `data.implementedIn:"pet-harness"`. A client must translate
that into "this backend does not serve memory" — an empty result would be a lie: "no memory"
and "cannot read memory" are different facts.

## 8. Not covered here (D5B and later)

- The "AI 与助手 → 记忆" page: list/filter/edit/forget/restore, the recycle bin, and the
  "share this with every role" confirmation (step ② of the migration). The wire surface and
  the `promote` helper exist; the UI does not.
- Memory injection into the model context (D5B): `user` scope always, `workspace`/`persona`
  only when the turn's identity names them, capped at 24 rows / 4 KiB, with the count of what
  did not fit. D5C adds the read side the model uses to fetch the rest (`memory.query` /
  `memory.read`, see §1).
- Durable hit counters: `hits`/`lastHitAt` are a local ranking heuristic and are **not**
  stored on the service (`note_recalled` keeps them in-process).
