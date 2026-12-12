# An external ACP client for `pet-harness acp --stdio`

`client.mjs` drives the gateway through the protocol's own TypeScript implementation
(`client()`, `ndJsonStream` and the schema published by `@agentclientprotocol/sdk` 2.x). It is
**not** a client written in this repository: the framing, the id correlation, the
request/notification routing and the parsing of every incoming `session/update` come from that
package.

`strict-schema.mjs` is the second, stricter layer: every inbound line is also validated
against the schema the same package ships (`schema/v1/schema.json`), so a key the schema does
not declare is **rejected** instead of being silently stripped — which is what the reference
implementation's zod schemas would do on their own. The same walk judges each **reply** the
gateway sends against the `$defs` entry the protocol declares for it, and a reply that declares
a key its entry does not name fails the run with the same exit code.

`crates/pet-harness/tests/h0_w72_acp_external.rs` runs both. What it lacks is stated in
`evidence/45/H0-W72-G3-acp-external-2026-11-18.md`: it has no user interface, and it is not
Zed. It proves the gateway's wire is accepted by the reference client implementation; it does
not prove that a particular editor renders the conversation well.

## Precondition

`node` (>= 20, for `Writable.toWeb`) on `PATH`, and `@agentclientprotocol/sdk` **2.x**
resolvable. 2.x is not a preference: `compaction_update` and `ContentChunk.messageId` were
added after the retired `@zed-industries/agent-client-protocol@0.4.5`, so that package cannot
check the frames this gate is about — the client says so and exits 5 rather than passing.

Either install it here:

```sh
cd crates/pet-harness/tests/acp-external
npm init -y
npm install @agentclientprotocol/sdk
```

…or point the test at an existing `node_modules`:

```sh
PET_ACP_SDK_DIR=/path/to/node_modules cargo test -p pet-harness --test h0_w72_acp_external
```

Without either, the test prints `SKIP (external client): …` and the in-repo wire client in
the same file still covers the protocol surface. It never passes silently on a missing
precondition without saying so.

## Running it by hand

```sh
node client.mjs \
  --binary target/debug/pet-harness.exe \
  --root /tmp/acp-root --workspace /tmp/acp-root/workspace \
  --script-a /tmp/acp-root/script-a.json --script-b /tmp/acp-root/script-b.json \
  --report /tmp/acp-root/report.json
```

`ACP_TRACE=1` echoes every observation to stderr as it happens. Omitted, `--report` writes the
report to stdout. The report is the machine-readable account the Rust test asserts on.

The scripts are the same scripted-provider format the other ACP tests use
(`Script::new(...).to_json()`): an array of turns with `text`, `reasoning`, `toolCalls` and
`delayMs`.

## What it does

`--scenario chain` (the default) is the full acceptance conversation: `initialize` →
`session/new` → a tool call with a permission card, a cancelled turn, one-turn-at-a-time, a
cancel that closes a pending card, unsupported methods refused out loud, `session/load`
replaying history after a restart, and a gateway that exits when its client closes the pipe.

`--scenario compaction` sends six ~1 800-token prompts against a 9 000-token window, so the
loop folds its history, and then reconnects and loads the session. The gateway may only
describe those cuts to a client that declared `clientCapabilities.session.compaction`:

| flag / env | effect |
| --- | --- |
| `--no-compaction`, `ACP_SESSION_COMPACTION=0` | `initialize` without the capability: the counter-example, where a cut must be silence |
| `--context-window`, `--max-output-tokens` | the window the gateway is started with (defaults: 32000/4096 for `chain`, 9000/400 for `compaction`) |
| `--profile` / `--no-profile` | the profile the gateway is started with (default `profile:acp-external`) |
| `--poison <mode>`, `ACP_POISON=<mode>` | the negative control, below |
| `--poison-origin control\|gateway` | whether the broken frame is counted as the control (`control`, default) or as a frame the gateway sent (`gateway`, which fails the run with exit 3) |

## What the report records

* `events` — the normalized log in arrival order, as the reference client dispatched it:
  `initialize`, `update`, `permission`, `permission-answered`, `prompt`, `declare`, `rpc-error`,
  `initialize-after-restart`, `loaded`.
* `counts` — what arrived, counted on the raw line before any parsing:
  `userMessageChunks` / `agentMessageChunks` / `agentThoughtChunks` and, for each, how many
  carried a `messageId`; `toolCalls`, `toolCallUpdates`, `compactionUpdates`,
  `compactionSummaryChunks`; `parsedChunksWithMessageId` / `parsedChunksWithoutMessageId` (the
  same question asked of the SDK's own parsed update, so a field the zod schema stripped is
  visible as a difference); and `rejectedFromGateway` / `rejectedFromPoison`.
* `messageIds` — the ids themselves, per channel, in arrival order. Chunks of one message share
  one id; the next message names a new one.
* `compaction` — the `compactionId`s, the statuses and the summary chunks' ids.
* `rejected` — every frame the strict layer refused, with the validator's own words. A frame
  the gateway sent that lands here also exits 3.
* `poison` — what the negative control broke and what the client said about it.
* `responses` — the strict verdict on each **reply** (`initialize`, `session/new`,
  `session/prompt`, `session/load`), judged against the `$defs` entry the protocol declares for
  it and **gated** (`ok` false anywhere fails the run with exit 3, like a rejected frame). The
  SDK's zod schemas strip a key they do not know, so this walk is the only layer that can see a
  reply declaring one: the `session/load` reply used to echo a top-level `sessionId` that
  `LoadSessionResponse` does not declare, and that is what the gate now refuses.

Two checks are this harness's requirements rather than the schema's, and are labelled
`requirement` in `rejected`: `chunk.messageId` (ACP makes it optional; this gateway claims
every content chunk names its message) and `compaction.capability` (ACP forbids sending
compaction frames to a client that did not declare the capability).

## The negative control

A gate is worth nothing until it is shown to fail on a frame that is wrong. `--poison` takes a
real accepted frame, breaks exactly one thing, and feeds it back through the same ingest path
the gateway's frames go through:

* `missing-messageid` — a received `agent_message_chunk` with its `messageId` deleted.
* `undeclared-compaction` — a received `compaction_update` judged against the capability rule
  with `session.compaction` withdrawn.

Exit codes: `0` every frame and every reply accepted (and the broken one rejected), `3` at
least one frame or reply was rejected by the strict layer, `4` `--poison` was asked for and the
broken frame was *accepted* (the control proved nothing), `5` usage or setup failure.
